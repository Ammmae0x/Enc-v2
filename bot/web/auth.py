"""Owner sign-in challenges live only in memory. Session hashes survive restarts."""

import asyncio
import hashlib
import hmac
import re
import secrets
import time
from pathlib import Path

from aiohttp import web

from bot import InlineKeyboardButton, InlineKeyboardMarkup, pyro
from bot.utils import local_db_utils
from bot.utils.db_utils import _save_local
from bot.utils.sqlite_state import State

from .intake import _primary_owner_id

KEY = web.AppKey("dashboard_auth", object)
_TELEGRAM_REPLAY_TTL = 360
_TELEGRAM_REPLAY_LIMIT = 512
_REVOCATION_KEY = "_revoked_before"
_TELEGRAM_REPLAY_KEY = "_telegram_replay"
_REPLAY_DIGEST_RE = re.compile(r"[0-9a-f]{64}")


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def _live_telegram_markers(markers, now):
    """Filter persisted digest-only markers without exposing or retaining initData."""
    if not isinstance(markers, dict):
        return {}
    return {
        key: expiration for key, expiration in markers.items()
        if isinstance(key, str) and _REPLAY_DIGEST_RE.fullmatch(key)
        and type(expiration) in (int, float) and now < expiration < float("inf")
    }


def address():
    from .server import _railway_public_host

    host = _railway_public_host()
    return f"https://{host}" if host else ""


class Auth:
    def __init__(self):
        self.pending = {}
        self.sessions = {}
        self.revoked_before = 0.0
        self.telegram_logins = {}
        self.streams = {}
        self.media_requests = {}
        self.lock = asyncio.Lock()
        self.next_request = 0

    async def start(self, app):
        state, _ = local_db_utils._get_state_status()
        self.owns_db = state is None
        self.db = state or await asyncio.to_thread(
            State, Path(local_db_utils.local_qdb).with_name("bot_state.sqlite3"), {}
        )
        try:
            if self.db is state:
                stored = await asyncio.to_thread(
                    local_db_utils.read_store, "web_sessions", None
                )
            else:
                stored = await asyncio.to_thread(self.db.read, "web_sessions", None)
            if stored is None:
                from bot.utils import db_utils

                if db_utils.is_mongo_store_active():
                    stored = await asyncio.to_thread(
                        db_utils.read_mongo_store, "web_sessions", {}
                    )
                    if isinstance(stored, dict) and stored:
                        await asyncio.to_thread(self.db.write, web_sessions=stored)
            self.sessions = dict(stored) if isinstance(stored, dict) else {}
            revocation = self.sessions.pop(_REVOCATION_KEY, {})
            if isinstance(revocation, dict):
                timestamp = revocation.get("timestamp")
                if type(timestamp) in (int, float) and 0 < timestamp < float("inf"):
                    self.revoked_before = timestamp
            persisted_markers = self.sessions.pop(_TELEGRAM_REPLAY_KEY, {})
            live_markers = _live_telegram_markers(persisted_markers, time.time())
            # Atomically issued sessions never exceed this limit. Do not accept
            # a corrupted over-cap marker set by silently evicting live entries.
            if len(live_markers) > 2 * _TELEGRAM_REPLAY_LIMIT:
                raise RuntimeError("Invalid persisted Telegram replay marker capacity")
            self.telegram_logins = live_markers
            if len(self.live()) != len(self.sessions) or self.telegram_logins != persisted_markers:
                async with self.lock:
                    await self.commit(self.live())
        except BaseException:
            await self.close(app)
            raise

    async def close(self, app):
        if self.owns_db:
            await asyncio.to_thread(self.db.close)

    def prune(self):
        for key, item in list(self.pending.items()):
            if item["until"] <= time.monotonic():
                del self.pending[key]

    def issue(self):
        self.prune()
        if len(self.pending) >= 5:
            self.pending.pop(next(iter(self.pending)))
        code = f"{secrets.randbelow(100000000):08d}"
        magic = secrets.token_urlsafe(32)
        challenge = secrets.token_urlsafe(32)
        key = digest(challenge)[:24]
        self.pending[key] = {
            "code": digest(code),
            "magic": digest(magic),
            "until": time.monotonic() + 300,
            "approved": False,
        }
        return key, challenge, code, magic

    def consume(self, value):
        self.prune()
        if not isinstance(value, str) or not value:
            return False
        hashed = digest(value)
        matches = [
            key
            for key, item in self.pending.items()
            if hmac.compare_digest(item["code"], hashed)
            | hmac.compare_digest(item["magic"], hashed)
        ]
        for key in matches:
            del self.pending[key]
        return bool(matches)

    async def send(self, interactive=False):
        key, challenge, code, magic = self.issue()
        asyncio.get_running_loop().call_later(300, self.prune)
        markup = None
        message = f"Dashboard code  {code}\nValid for 5 minutes. Never share this code."
        if interactive:
            message += (
                "\nApprove only if you just requested this login in your browser."
            )
            markup = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(label, callback_data=f"web_{action}_{key}")
                        for label, action in (
                            ("Approve Login", "yes"),
                            ("Reject", "no"),
                        )
                    ]
                ]
            )
        else:
            message += f"\n{address()}/login?code={magic}"
        try:
            await pyro.send_message(
                _primary_owner_id(),
                message,
                reply_markup=markup,
                disable_web_page_preview=True,
            )
        except (Exception, asyncio.CancelledError) as exc:
            self.pending.pop(key, None)
            if isinstance(exc, asyncio.CancelledError):
                raise
            raise web.HTTPServiceUnavailable() from None
        return challenge

    def valid(self, sid):
        return self.sessions.get(sid, {}).get("expires_at", 0) > time.time()

    def live(self):
        return {k: v for k, v in self.sessions.items() if self.valid(k)}

    def write(self, rows):
        db = getattr(self, "db", None)
        state, _ = local_db_utils._get_state_status()
        if db is None or db is state:
            return local_db_utils._commit(web_sessions=rows) is not False
        if local_db_utils.is_store_unhydrated("web_sessions"):
            return False
        from bot.utils import db_utils
        from bot.utils.sqlite_state import WriteReceipt

        receipt = WriteReceipt()
        reserved = None
        with db.lock:
            ok = receipt.run(lambda: db.write(web_sessions=rows)) is not False
            if ok and db_utils.is_mongo_store_active():
                reserved = db_utils.reserve_mongo_store_seq({"web_sessions": rows})
        if not ok:
            return False
        if reserved:
            def _rollback_if_latest() -> None:
                try:
                    with db.lock:
                        if db_utils.is_latest_mongo_store_seq(reserved):
                            receipt.rollback()
                except Exception as rb_exc:  # noqa: BLE001
                    import logging

                    logging.getLogger(__name__).warning(
                        "[web.auth] Failed rolling back SQLite web_sessions: %s", type(rb_exc).__name__
                    )

            try:
                if not db_utils.mirror_state_stores(
                    {"web_sessions": rows},
                    raise_on_error=False,
                    _seqs=reserved,
                ):
                    import logging

                    _rollback_if_latest()
                    logging.getLogger(__name__).warning(
                        "[web.auth] Failed mirroring web_sessions to MongoDB."
                    )
                    return False
            except Exception as exc:  # noqa: BLE001
                import logging

                _rollback_if_latest()
                logging.getLogger(__name__).warning(
                    "[web.auth] Failed mirroring web_sessions to MongoDB: %s", type(exc).__name__
                )
                return False
        return True

    async def commit(self, rows, revoke_all=False, *, revoked_before=None, telegram_markers=None):
        cutoff = self.revoked_before if revoked_before is None else revoked_before
        markers = _live_telegram_markers(
            self.telegram_logins if telegram_markers is None else telegram_markers, time.time()
        )
        stored = dict(rows)
        if cutoff:
            stored[_REVOCATION_KEY] = {"timestamp": cutoff}
        if markers:
            stored[_TELEGRAM_REPLAY_KEY] = markers
        try:
            if not await _save_local(self.write, stored):
                raise web.HTTPServiceUnavailable()
        except Exception as exc:
            raise web.HTTPServiceUnavailable() from exc
        self.sessions = rows
        self.telegram_logins = markers
        self.revoked_before = cutoff
        if revoke_all:
            self.pending.clear()
        for event, key in self.streams.items():
            if revoke_all or (key and key not in rows):
                event.set()
        for task, (key, transport) in list(self.media_requests.items()):
            if revoke_all or (key and key not in rows):
                if transport is not None:
                    transport.close()
                task.cancel()

    async def touch(self, sid):
        async with self.lock:
            if not self.valid(sid):
                if sid in self.sessions:
                    await self.commit(self.live())
                return False
            row = self.sessions[sid]
            if time.time() - row["last_seen"] >= 60:
                await self.commit(
                    {**self.live(), sid: dict(row, last_seen=time.time())}
                )
            return True

    def _propose_telegram_markers(self, raw_digest, signature, auth_date):
        from .telegram_webapp import DEFAULT_MAX_AUTH_AGE

        now = time.time()
        markers = _live_telegram_markers(self.telegram_logins, now)
        # Domain-separated keys block equivalent query encodings through the
        # verified canonical signature without storing the signature itself.
        keys = {digest("raw:" + raw_digest), digest("signature:" + signature)}
        if auth_date < self.revoked_before or now - auth_date > DEFAULT_MAX_AUTH_AGE or keys & markers.keys():
            raise web.HTTPUnauthorized()
        if len(markers) + len(keys) > 2 * _TELEGRAM_REPLAY_LIMIT:
            raise web.HTTPServiceUnavailable()
        # Cover the inclusive maximum-age boundary, including allowed future skew.
        expires = max(now + _TELEGRAM_REPLAY_TTL, auth_date + DEFAULT_MAX_AUTH_AGE + 1)
        markers.update(dict.fromkeys(keys, expires))
        return markers

    async def create(self, old, remember, ip, ua, *, telegram=None):
        async with self.lock:
            markers = self._propose_telegram_markers(*telegram) if telegram is not None else None
            rows = self.live()
            rows.pop(old, None)
            while len(rows) >= 32:
                del rows[min(rows, key=lambda k: rows[k]["last_seen"])]
            now = time.time()
            sid = secrets.token_urlsafe(32)
            ttl = 2592000 if remember else 28800
            rows[digest(sid)] = {
                "created_at": now,
                "expires_at": now + ttl,
                "last_seen": now,
                "ip": ip,
                "ua": ua[:180],
                "remember": remember,
            }
            await self.commit(rows, telegram_markers=markers)
            return sid, ttl

    async def revoke(self, prefix=None):
        async with self.lock:
            rows = self.live()
            remaining = {k: v for k, v in rows.items() if prefix and not k.startswith(prefix)}
            cutoff = max(self.revoked_before, time.time()) if prefix is None or remaining != rows else None
            await self.commit(remaining, prefix is None, revoked_before=cutoff)


async def web_cmd(event, args, client=None):
    from . import _runner, owner_status

    if event.sender_id != _primary_owner_id():
        return
    if not _runner:
        return await event.reply(owner_status())
    state = _runner.app[KEY]
    action = (args or "").strip().lower()
    if action in ("logout", "revoke"):
        await state.revoke()
        return await event.reply("Dashboard sessions revoked.")
    if action == "status":
        return await event.reply(
            f"{owner_status()}\n{address()}\nActive sessions {len(state.live())}"
        )
    if action not in ("", "login"):
        return await event.reply("Use /web login, /web status or /web revoke.")
    await state.send()
    if event.chat_id != event.sender_id:
        await event.reply("Check your private messages.")


async def approval(client, query):
    from . import _runner

    if not _runner or query.from_user.id != _primary_owner_id():
        return await query.answer("Unavailable")
    state = _runner.app[KEY]
    state.prune()
    parts = query.data.split("_", 2)
    if len(parts) != 3 or parts[1] not in ("yes", "no"):
        return await query.answer("Unavailable")
    _, choice, key = parts
    if key not in state.pending:
        return await query.answer("Expired")
    if choice == "yes":
        state.pending[key]["approved"] = True
    else:
        del state.pending[key]
    await query.answer("Approved" if choice == "yes" else "Rejected")
    await query.edit_message_reply_markup(reply_markup=None)
