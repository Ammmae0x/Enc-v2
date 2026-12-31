"""Telegram Mini App initData HMAC-SHA256 verification and /dashboard launcher."""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from typing import Any
from urllib.parse import parse_qsl

from bot.config import conf

DEFAULT_MAX_AUTH_AGE = 300
MAX_FUTURE_SKEW = 60


def is_enabled(state: Any = None) -> bool:
    """Return True only when telegram_webapp_enabled is explicitly enabled."""
    from bot.utils.intel_settings import get_runtime_flag

    return bool(get_runtime_flag("telegram_webapp_enabled", False, state))


def _owner_ids(owner_raw: str | None = None) -> set[int]:
    raw = str(getattr(conf, "OWNER", "") if owner_raw is None else owner_raw).split()
    out: set[int] = set()
    for token in raw:
        try:
            uid = int(token)
        except ValueError:
            continue
        if uid > 0:
            out.add(uid)
    return out


def verify_init_data(
    init_data: str,
    bot_token: str | None = None,
    *,
    owner_raw: str | None = None,
    now: float | None = None,
    max_age: int = DEFAULT_MAX_AUTH_AGE,
) -> dict[str, Any]:
    """Validate Telegram WebApp initData signature and owner allowlist.

    Raises ValueError on any invalid, expired, tampered, or unauthorized payload.
    """
    token = (getattr(conf, "BOT_TOKEN", "") if bot_token is None else bot_token) or ""
    if not token:
        raise ValueError("Bot token unavailable")
    if not isinstance(init_data, str) or not init_data.strip() or len(init_data) > 8192:
        raise ValueError("Missing or oversized initData")

    pairs = parse_qsl(init_data, keep_blank_values=True, strict_parsing=False)
    if not pairs:
        raise ValueError("Malformed initData")

    data: dict[str, str] = {}
    for key, val in pairs:
        if key in data:
            raise ValueError("Duplicate initData field")
        data[key] = val

    received_hash = data.pop("hash", "")
    if not received_hash or len(received_hash) != 64:
        raise ValueError("Missing initData hash")

    data_check_string = "\n".join(f"{k}={data[k]}" for k in sorted(data))
    secret_key = hmac.new(b"WebAppData", token.encode("utf-8"), hashlib.sha256).digest()
    expected_hash = hmac.new(
        secret_key, data_check_string.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(expected_hash, received_hash.lower()):
        raise ValueError("Invalid initData signature")

    auth_date_raw = data.get("auth_date", "")
    try:
        auth_date = int(auth_date_raw)
    except ValueError as exc:
        raise ValueError("Invalid auth_date") from exc
    current = float(time.time() if now is None else now)
    if auth_date > current + MAX_FUTURE_SKEW:
        raise ValueError("auth_date is in the future")
    if (current - auth_date) > max(60, int(max_age)):
        raise ValueError("initData expired")

    user_raw = data.get("user", "")
    try:
        user = json.loads(user_raw) if user_raw else None
    except ValueError as exc:
        raise ValueError("Invalid user JSON") from exc
    if not isinstance(user, dict) or "id" not in user:
        raise ValueError("Missing Telegram user")
    raw_uid = user.get("id")
    if isinstance(raw_uid, bool) or not isinstance(raw_uid, int) or raw_uid <= 0:
        raise ValueError("Invalid Telegram user id")
    user_id = raw_uid

    allowed = _owner_ids(owner_raw)
    if not allowed or user_id not in allowed:
        raise PermissionError("User is not authorized for this dashboard")

    return {
        "user_id": user_id,
        "username": str(user.get("username") or "")[:64],
        "first_name": str(user.get("first_name") or "")[:64],
        "auth_date": auth_date,
        "_signature": expected_hash,
        "query_id": str(data.get("query_id") or "")[:128],
    }


def webapp_url() -> str:
    """Return the HTTPS dashboard URL if configured on Railway or env."""
    from .auth import address

    url = address()
    return url if url.startswith("https://") else ""


async def dashboard_cmd(event, args, client=None):
    """Send an inline WebApp button launching the Enc-v2 Telegram Mini App."""
    from bot import InlineKeyboardButton, InlineKeyboardMarkup
    from bot.utils.msg_utils import user_is_owner

    if not user_is_owner(event.sender_id):
        return
    url = webapp_url()
    if not url:
        return await event.reply(
            "Dashboard HTTPS URL is not configured yet (set RAILWAY_PUBLIC_DOMAIN)."
        )
    if is_enabled():
        try:
            from pyrogram.types import WebAppInfo

            btn = InlineKeyboardButton("Open Media OS", web_app=WebAppInfo(url=url))
            return await event.reply(
                "Launch the Enc-v2 Media OS Mini App below.",
                reply_markup=InlineKeyboardMarkup([[btn]]),
            )
        except Exception as exc:  # noqa: BLE001 - fall back to regular URL button
            import logging
            logging.getLogger(__name__).debug("WebAppInfo unavailable, falling back to URL button: %s", exc)
    btn = InlineKeyboardButton("Open Dashboard", url=url)
    return await event.reply(
        "Open the Enc-v2 Dashboard below (enable `telegram_webapp_enabled` for zero-OTP Mini App launch).",
        reply_markup=InlineKeyboardMarkup([[btn]]),
    )
