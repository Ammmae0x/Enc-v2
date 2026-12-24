"""Multi-channel alerting hub (Telegram, Discord, ntfy, webhook) with cooldown dedup."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import math
import re
import time
from typing import Any

from bot import _LoopBoundLock
from bot.utils import local_db_utils

CHANNELS = ("telegram", "discord", "ntfy", "webhook")
ALERT_TYPES = (
    "stalled_queue",
    "oom_storm",
    "disk_pressure",
    "encode_failure_burst",
    "test",
)
MASK = "••••••••"
MAX_RULES = 16
STORE_KEY = "alerts_hub"
DEFAULT_COOLDOWN_SEC = 900
MIN_COOLDOWN_SEC = 0
MAX_COOLDOWN_SEC = 86400
MAX_COOLDOWN_ENTRIES = 1024

_lock = _LoopBoundLock()
_rules: dict[str, dict[str, Any]] = {}
_last_sent: dict[tuple[str, str], float] = {}
_last_sent_exp: dict[tuple[str, str], float] = {}
_loaded = False
_log = logging.getLogger(__name__)


def is_enabled(state: Any = None) -> bool:
    """Return True only when alerts_hub_enabled is explicitly enabled."""
    from bot.utils.intel_settings import get_runtime_flag

    return bool(get_runtime_flag("alerts_hub_enabled", False, state))


def reset_memory(*, clear_loaded: bool = True) -> None:
    """Clear in-memory alert rules and cooldowns (used by tests)."""
    global _loaded
    _rules.clear()
    _last_sent.clear()
    _last_sent_exp.clear()
    if clear_loaded:
        _loaded = False


def _validate_cooldown_sec(raw: Any) -> int:
    """Validate cooldown_sec as a finite integer in [0, 86400], raising APIError(400) otherwise."""
    from bot.web.ops import APIError

    if isinstance(raw, bool) or raw is None:
        raise APIError(f"cooldown_sec must be an integer between {MIN_COOLDOWN_SEC} and {MAX_COOLDOWN_SEC}")
    if isinstance(raw, float):
        if not math.isfinite(raw) or not raw.is_integer():
            raise APIError(f"cooldown_sec must be a finite integer between {MIN_COOLDOWN_SEC} and {MAX_COOLDOWN_SEC}")
        val = int(raw)
    elif isinstance(raw, int):
        val = raw
    elif isinstance(raw, str):
        s = raw.strip()
        if not s:
            raise APIError(f"cooldown_sec must be an integer between {MIN_COOLDOWN_SEC} and {MAX_COOLDOWN_SEC}")
        try:
            fval = float(s)
        except ValueError:
            raise APIError(f"cooldown_sec must be an integer between {MIN_COOLDOWN_SEC} and {MAX_COOLDOWN_SEC}") from None
        if not math.isfinite(fval) or not fval.is_integer():
            raise APIError(f"cooldown_sec must be a finite integer between {MIN_COOLDOWN_SEC} and {MAX_COOLDOWN_SEC}")
        val = int(fval)
    else:
        raise APIError(f"cooldown_sec must be an integer between {MIN_COOLDOWN_SEC} and {MAX_COOLDOWN_SEC}")
    if not (MIN_COOLDOWN_SEC <= val <= MAX_COOLDOWN_SEC):
        raise APIError(f"cooldown_sec must be between {MIN_COOLDOWN_SEC} and {MAX_COOLDOWN_SEC}")
    return val


def _coerce_runtime_cooldown(raw: Any) -> int:
    if isinstance(raw, bool) or raw is None:
        return DEFAULT_COOLDOWN_SEC
    try:
        fval = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_COOLDOWN_SEC
    if not math.isfinite(fval):
        return DEFAULT_COOLDOWN_SEC
    return max(MIN_COOLDOWN_SEC, min(MAX_COOLDOWN_SEC, int(fval)))


def _prune_cooldowns(now_ts: float) -> None:
    """Remove expired cooldown entries and enforce the hard MAX_COOLDOWN_ENTRIES RAM cap."""
    expired = [
        k
        for k, exp in list(_last_sent_exp.items())
        if now_ts >= exp
    ]
    for k in expired:
        _last_sent_exp.pop(k, None)
        _last_sent.pop(k, None)
    # Also prune entries inserted directly into _last_sent without an explicit expiry
    stale = [
        k
        for k, sent_ts in list(_last_sent.items())
        if k not in _last_sent_exp and (now_ts - sent_ts) >= MAX_COOLDOWN_SEC
    ]
    for k in stale:
        _last_sent.pop(k, None)
    if len(_last_sent) > MAX_COOLDOWN_ENTRIES:
        excess = len(_last_sent) - MAX_COOLDOWN_ENTRIES
        oldest_keys = sorted(_last_sent, key=lambda k: _last_sent[k])[:excess]
        for k in oldest_keys:
            _last_sent.pop(k, None)
            _last_sent_exp.pop(k, None)


def _record_sent(key: tuple[str, str], ts: float, cooldown_sec: int) -> None:
    _prune_cooldowns(ts)
    if cooldown_sec <= 0:
        _last_sent.pop(key, None)
        _last_sent_exp.pop(key, None)
        return
    if key not in _last_sent and len(_last_sent) >= MAX_COOLDOWN_ENTRIES:
        oldest = min(_last_sent, key=lambda k: _last_sent[k])
        _last_sent.pop(oldest, None)
        _last_sent_exp.pop(oldest, None)
    _last_sent[key] = ts
    _last_sent_exp[key] = ts + cooldown_sec


async def _load_locked(*, force: bool = False) -> bool:
    global _rules, _loaded
    if _loaded and not force:
        return True
    try:
        state, closed = await asyncio.to_thread(local_db_utils._get_state_status)
        if state is not None:
            raw = await asyncio.to_thread(local_db_utils.read_store, STORE_KEY, {})
        elif closed:
            return False
        else:
            from bot.utils import db_utils

            if not db_utils.is_mongo_store_active():
                return True
            # Distinguish a backend failure from a legitimately missing store.
            raw = await asyncio.to_thread(db_utils.read_mongo_store, STORE_KEY, {})
        if not isinstance(raw, dict):
            return False
        _rules = dict(raw)
        _loaded = True
        return True
    except Exception:  # noqa: BLE001 - preserve cached rules and retry later
        return False


async def load() -> None:
    """Load persisted alert rules from SQLite/MongoDB state."""
    async with _lock:
        await _load_locked(force=True)


def snapshot() -> dict[str, Any]:
    """Return dashboard-safe rules snapshot with secrets masked."""
    items = []
    for row in _rules.values():
        items.append(
            {
                "name": row["name"],
                "channel": row["channel"],
                "enabled": bool(row.get("enabled", True)),
                "events": list(row.get("events", [])),
                "cooldown_sec": _coerce_runtime_cooldown(row.get("cooldown_sec", DEFAULT_COOLDOWN_SEC)),
                "has_target": bool(row.get("target")),
                "target": _mask_target(row["channel"], row.get("target", "")),
                "secret": MASK if row.get("secret") else "",
            }
        )
    return {
        "enabled": is_enabled(),
        "items": items,
        "channels": list(CHANNELS),
        "events": list(ALERT_TYPES),
        "max_rules": MAX_RULES,
    }


async def loaded_snapshot() -> dict[str, Any]:
    """Hydrate once on demand before presenting the existing masked snapshot."""
    async with _lock:
        if not await _load_locked():
            raise RuntimeError("Alert storage could not be loaded")
        return snapshot()


def _mask_target(channel: str, target: str) -> str:
    if channel == "telegram":
        return "Owner DM"
    if not target:
        return ""
    if "://" in target:
        parts = target.split("/", 3)
        return f"{parts[0]}//{parts[2]}/…" if len(parts) >= 3 else target
    return target[:48]


async def change(action: str, data: dict[str, Any]) -> dict[str, Any]:
    """Create, update, test, or delete an alert hub channel."""
    from bot.web.intake import resolve_and_validate_public_http_url
    from bot.web.ops import APIError

    global _rules
    name = data.get("name")
    if not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,48}", name):
        raise APIError("Use a 1–48 character alert channel name")

    async with _lock:
        if not await _load_locked(force=False):
            raise APIError("Alert storage could not be loaded", 503)
        old = _rules.get(name, {})
        updated = dict(_rules)
        if action == "save":
            if not old and len(updated) >= MAX_RULES:
                raise APIError(f"Maximum {MAX_RULES} alert channels")
            channel = str(data.get("channel", old.get("channel", ""))).strip().lower()
            if channel not in CHANNELS:
                raise APIError(f"Channel must be one of: {', '.join(CHANNELS)}")
            events = data.get("events", old.get("events", list(ALERT_TYPES[:-1])))
            if (
                not isinstance(events, list)
                or not events
                or any(e not in ALERT_TYPES for e in events)
            ):
                raise APIError("Invalid alert events list")
            enabled = data.get("enabled", old.get("enabled", True))
            if type(enabled) is not bool:
                raise APIError("enabled must be a boolean")
            raw_cooldown = (
                data["cooldown_sec"]
                if "cooldown_sec" in data
                else old.get("cooldown_sec", DEFAULT_COOLDOWN_SEC)
            )
            cooldown = _validate_cooldown_sec(raw_cooldown)
            raw_target = data.get("target")
            if channel == "telegram":
                target = "owner_dm"
            else:
                cand = raw_target if (isinstance(raw_target, str) and raw_target.strip() and "…" not in raw_target) else old.get("target", "")
                target = await resolve_and_validate_public_http_url(
                    cand, fail_closed_on_dns_error=True
                )
            secret = data.get("secret", MASK)
            if secret == MASK:
                secret = old.get("secret", "") if old.get("target") == target else ""
            if not isinstance(secret, str) or len(secret) > 512:
                raise APIError("Invalid signing secret")
            updated[name] = {
                "name": name,
                "channel": channel,
                "target": target,
                "events": list(dict.fromkeys(events)),
                "enabled": enabled,
                "cooldown_sec": cooldown,
                "secret": secret,
            }
        elif not old:
            raise APIError("Unknown alert channel", 404)
        elif action == "delete":
            del updated[name]
        elif action == "test":
            ok = await dispatch_rule(
                old,
                "test",
                "Test alert from Enc-v2 Alerts Hub",
                severity="info",
                force=True,
            )
            return {"ok": True, "delivered": ok}
        else:
            raise APIError("Invalid alerts action")

        ok = await asyncio.to_thread(local_db_utils._commit, **{STORE_KEY: updated})
        if ok is False:
            raise APIError("Alerts storage unavailable", 503)
        _rules = updated
        if action == "delete":
            # Keep the existing cooldown state if persistence refuses the
            # deletion. Only remove it after the saved rule actually changes.
            for k in [k for k in _last_sent if k[0] == name]:
                _last_sent.pop(k, None)
                _last_sent_exp.pop(k, None)
    return {"ok": True}


def format_payload(rule: dict[str, Any], event_type: str, message: str, severity: str = "warn", details: dict[str, Any] | None = None) -> tuple[bytes, dict[str, str]]:
    """Build HTTP payload and headers for Discord, ntfy, or generic signed webhook."""
    channel = rule["channel"]
    clean_msg = f"[Enc-v2 · {severity.upper()} · {event_type}] {message}"[:1800]
    if channel == "discord":
        body = json.dumps(
            {"content": clean_msg, "allowed_mentions": {"parse": []}},
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        return body, {"Content-Type": "application/json"}
    if channel == "ntfy":
        prio = "5" if severity in ("crit", "critical") else "4" if severity == "warn" else "3"
        return clean_msg.encode("utf-8"), {
            "Title": f"Enc-v2 {event_type}",
            "Priority": prio,
            "Tags": "warning" if severity != "info" else "white_check_mark",
        }
    event_doc: dict[str, Any] = {
        "event": event_type,
        "severity": severity,
        "message": message[:500],
        "timestamp": round(time.time(), 3),
    }
    if details:
        event_doc["details"] = details
    body = json.dumps(event_doc, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if rule.get("secret"):
        sig = hmac.new(rule["secret"].encode("utf-8"), body, hashlib.sha256).hexdigest()
        headers["X-Enc-Signature"] = f"sha256={sig}"
    return body, headers


async def dispatch_rule(
    rule: dict[str, Any],
    event_type: str,
    message: str,
    *,
    severity: str = "warn",
    details: dict[str, Any] | None = None,
    force: bool = False,
    now: float | None = None,
) -> bool:
    """Deliver one alert respecting per-(rule, event) cooldown unless force=True."""
    if not force and not rule.get("enabled", True):
        return False
    ts = float(now if now is not None else time.monotonic())
    key = (rule["name"], event_type)
    cooldown = _coerce_runtime_cooldown(rule.get("cooldown_sec", DEFAULT_COOLDOWN_SEC))
    last = _last_sent.get(key)
    if not force and cooldown > 0 and last is not None and (ts - last) < cooldown:
        return False

    channel = rule["channel"]
    if channel == "telegram":
        try:
            from bot import pyro
            from bot.web.intake import _primary_owner_id

            owner_id = _primary_owner_id()
            if not owner_id:
                return False
            await pyro.send_message(
                owner_id,
                f"Enc-v2 Alert [{severity.upper()}] · {event_type}\n{message[:1500]}",
                disable_web_page_preview=True,
            )
            _record_sent(key, ts, cooldown)
            return True
        except Exception:  # noqa: BLE001
            _log.debug("Telegram alert delivery failed for %s", rule["name"])
            return False

    from bot.utils.public_http import request

    body, headers = format_payload(rule, event_type, message, severity=severity, details=details)
    try:
        async with asyncio.timeout(10), request("POST", rule["target"], data=body, headers=headers) as resp:
            if 200 <= resp.status < 300:
                _record_sent(key, ts, cooldown)
                return True
    except Exception:  # noqa: BLE001
        _log.debug("Alert channel %s delivery failed", rule["name"])
    return False


def detect_conditions(metrics: dict[str, Any]) -> list[tuple[str, str, str]]:
    """Pure anomaly evaluator returning (event_type, severity, message) tuples."""
    alerts: list[tuple[str, str, str]] = []
    disk_pct = metrics.get("disk_pct")
    if isinstance(disk_pct, (int, float)) and disk_pct >= float(metrics.get("disk_threshold_pct", 90)):
        alerts.append(("disk_pressure", "crit" if disk_pct >= 95 else "warn", f"Disk usage at {disk_pct:.1f}%"))

    oom_count = int(metrics.get("oom_events_recent", 0) or 0)
    if oom_count >= int(metrics.get("oom_threshold", 2)):
        alerts.append(("oom_storm", "crit", f"{oom_count} OOM / memory-pressure events detected recently"))

    stalled_sec = float(metrics.get("queue_stalled_seconds", 0) or 0)
    queue_len = int(metrics.get("queue_length", 0) or 0)
    if queue_len > 0 and not metrics.get("paused") and stalled_sec >= float(metrics.get("stall_threshold_sec", 1800)):
        alerts.append(("stalled_queue", "warn", f"Queue stalled for {int(stalled_sec // 60)}m with {queue_len} item(s)"))

    fail_burst = int(metrics.get("recent_failures", 0) or 0)
    if fail_burst >= int(metrics.get("failure_threshold", 3)):
        alerts.append(("encode_failure_burst", "warn", f"{fail_burst} encode failures in the recent window"))
    return alerts


async def evaluate_and_notify(metrics: dict[str, Any], *, enabled: bool | None = None, now: float | None = None) -> int:
    """Zero-overhead no-op when disabled; evaluates rules and notifies matching channels."""
    if enabled is None:
        enabled = is_enabled()
    if not enabled:
        return 0
    conditions = detect_conditions(metrics)
    if not conditions:
        return 0
    async with _lock:
        if not await _load_locked():
            return 0
        rules = list(_rules.values())
    sent = 0
    for rule in rules:
        if not rule.get("enabled", True):
            continue
        subscribed = set(rule.get("events", ()))
        for ev_type, severity, message in conditions:
            if ev_type in subscribed and await dispatch_rule(
                rule, ev_type, message, severity=severity, now=now
            ):
                sent += 1
    return sent
