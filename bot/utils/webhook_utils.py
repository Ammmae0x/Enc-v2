"""Owner-managed webhook subscriptions with bounded, best-effort delivery."""

import asyncio
import hashlib
import hmac
import json
import logging
import re
import time
from urllib.parse import urlsplit

from bot import _LoopBoundLock
from bot.utils import local_db_utils

EVENTS = (
    "encode_completed",
    "encode_failed",
    "quarantined",
    "queue_drained",
    "disk_guard",
    "pre_encode",
    "post_encode",
    "on_delivery",
)
FORMATS = ("discord", "slack", "json")
MASK = "••••••••"
_lock = _LoopBoundLock()
_hooks = {}
_pending = asyncio.Queue(maxsize=128)
_workers = set()
_log = logging.getLogger(__name__)


async def load():
    global _hooks
    async with _lock:
        try:
            raw = await asyncio.to_thread(local_db_utils.read_store, "webhooks", None)
        except Exception as exc:  # noqa: BLE001
            _log.warning("Failed to load webhooks from state store: %s", exc)
            return
        if isinstance(raw, dict):
            _hooks = dict(raw)


def snapshot():
    items = []
    for row in _hooks.values():
        parts = urlsplit(row["url"])
        items.append(
            {
                **row,
                "secret": MASK if row["secret"] else "",
                "url": f"{parts.scheme}://{parts.netloc}/…",
            }
        )
    return {"items": items, "events": EVENTS, "formats": FORMATS}


async def change(action, data):
    from bot.web.intake import resolve_and_validate_public_http_url
    from bot.web.ops import APIError

    global _hooks
    name = data.get("name")
    if not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,48}", name):
        raise APIError("Use a 1–48 character webhook name")
    async with _lock:
        old = _hooks.get(name, {})
        updated = dict(_hooks)
        if action == "save":
            if not old and len(updated) >= 24:
                raise APIError("Maximum 24 webhooks")
            url = await resolve_and_validate_public_http_url(
                data.get("url") or old.get("url"), fail_closed_on_dns_error=True
            )
            fmt = data.get("format", old.get("format", "json"))
            events = data.get("events", old.get("events", list(EVENTS)))
            enabled = data.get("enabled", old.get("enabled", True))
            secret = data.get("secret", MASK)
            if secret == MASK:
                secret = old.get("secret", "") if old.get("url") == url else ""
            if (
                fmt not in FORMATS
                or not isinstance(events, list)
                or not events
                or any(e not in EVENTS for e in events)
                or type(enabled) is not bool
                or not isinstance(secret, str)
                or len(secret) > 512
            ):
                raise APIError("Invalid webhook options")
            updated[name] = {
                "name": name,
                "url": url,
                "format": fmt,
                "enabled": enabled,
                "events": list(dict.fromkeys(events)),
                "secret": secret,
            }
        elif not old:
            raise APIError("Unknown webhook", 404)
        elif action == "test":
            if not _enqueue(old, {"event": "test", "timestamp": time.time()}):
                raise APIError("Dispatcher busy", 503)
            return {"ok": True, "queued": True}
        elif action == "delete":
            del updated[name]
        else:
            raise APIError("Invalid webhook operation")
        write = asyncio.create_task(
            asyncio.to_thread(local_db_utils._commit, webhooks=updated)
        )
        try:
            if not await asyncio.shield(write):
                raise APIError("Webhook storage unavailable", 503)
        except asyncio.CancelledError:
            if await write and not await asyncio.to_thread(
                local_db_utils._commit, webhooks=_hooks
            ):
                _log.error("Failed to restore webhook store")
            raise
        _hooks = updated
    return {"ok": True}


def payload(hook, event):
    fmt = hook["format"]
    data = event
    if fmt != "json":
        text = f"Enc-v2 · {event['event'].replace('_', ' ').title()}"
        if event.get("name"):
            text += " · " + event["name"][:240]
        if fmt == "discord":
            data = {"content": text, "allowed_mentions": {"parse": []}}
        else:
            data = {
                "text": text.replace("&", "&amp;")
                .replace("<", "&lt;")
                .replace(">", "&gt;")
            }
    body = json.dumps(
        data, ensure_ascii=False, allow_nan=False, separators=(",", ":")
    ).encode()
    headers = {"Content-Type": "application/json"}
    if fmt == "json" and hook.get("secret"):
        headers["X-Enc-Signature"] = (
            "sha256="
            + hmac.new(hook["secret"].encode(), body, hashlib.sha256).hexdigest()
        )
    return body, headers


async def deliver(hook, event):
    from bot.utils.public_http import request
    from bot.web.ops import APIError

    body, headers = payload(hook, event)
    for attempt in range(3):
        try:
            async with (
                asyncio.timeout(10),
                request("POST", hook["url"], data=body, headers=headers) as response,
            ):
                if 200 <= response.status < 300:
                    return True
                if response.status < 500 and response.status != 429:
                    return False
        except (APIError, ValueError):
            return False
        except Exception:  # noqa: BLE001 - isolate vendor failures without exposing URLs
            # Never log exceptions containing endpoint credentials or query strings.
            _log.debug("Webhook transport unavailable for %s", hook["name"])
        if attempt < 2:
            await asyncio.sleep(2**attempt)
    return False


async def _drain():
    while not _pending.empty():
        hook, event = _pending.get_nowait()
        try:
            if _hooks.get(hook["name"]) is hook and not await deliver(hook, event):
                _log.warning("Webhook delivery failed for %s", hook["name"])
        except Exception:  # noqa: BLE001 - isolate vendor failures without exposing URLs
            _log.warning("Webhook event discarded")
        finally:
            _pending.task_done()


def _enqueue(hook, event):
    try:
        loop = asyncio.get_running_loop()
        _pending.put_nowait((hook, event))
    except (asyncio.QueueFull, RuntimeError):
        return False
    if sum(not task.done() for task in _workers) < 4:
        task = loop.create_task(_drain())
        _workers.add(task)
        task.add_done_callback(_workers.discard)
    return True


def emit(event, **details):
    for hook in _hooks.values():
        if hook["enabled"] and event in hook["events"]:
            _enqueue(hook, {"event": event, "timestamp": time.time(), **details})


async def stop():
    global _pending
    for task in tuple(_workers):
        task.cancel()
    await asyncio.gather(*_workers, return_exceptions=True)
    while not _pending.empty():
        _pending.get_nowait()
        _pending.task_done()
    # Queue.join binds its completion event to the previous loop.
    _pending = asyncio.Queue(maxsize=128)


async def webhook_cmd(event, args, client=None):
    """Owner only. /webhook list | save NAME FORMAT URL [events,csv] | test|enable|disable|delete NAME"""
    from bot.utils.msg_utils import user_is_owner
    from bot.web.ops import APIError

    if not user_is_owner(event.sender_id):
        return
    tokens = (args or "").split() or ["list"]
    action = tokens[0].lower()
    if action == "list":
        lines = [
            f"{h['name']} · {h['format']} · {'on' if h['enabled'] else 'off'} · {', '.join(h['events'])}"
            for h in snapshot()["items"]
        ]
        return await event.reply("\n".join(lines) or "No webhooks configured.")
    if len(tokens) < 2:
        return await event.reply(webhook_cmd.__doc__)
    data = {"name": tokens[1]}
    if action == "save" and len(tokens) in (4, 5):
        data.update(format=tokens[2], url=tokens[3])
        if len(tokens) == 5:
            data["events"] = tokens[4].split(",")
    elif action in ("enable", "disable"):
        data["enabled"] = action == "enable"
        action = "save"
    elif action not in ("test", "delete"):
        return await event.reply(webhook_cmd.__doc__)
    try:
        await change(action, data)
    except APIError as exc:
        return await event.reply(exc.message)
    await event.reply(
        "Webhook test queued." if action == "test" else "Webhook updated."
    )
