"""Optional RBAC roles and SHA-256 hashed scoped API keys (zero overhead when off)."""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import threading
import time
from typing import Any

from bot.utils import local_db_utils

ROLES: dict[str, frozenset[str]] = {
    "owner": frozenset({"*"}),
    "admin": frozenset({"*"}),
    "operator": frozenset(
        {
            "read",
            "enqueue",
            "queue_write",
            "encode_control",
            "studio_write",
            "workflow_write",
        }
    ),
    "viewer": frozenset({"read"}),
    "ingest": frozenset({"read_minimal", "enqueue"}),
}

_DENY_PERMISSION = "__deny__"

_READ_GET_EXACT = frozenset(
    {
        "/",
        "/app.js",
        "/app.css",
        "/api/stream",
        "/api/queue",
        "/api/queue/inspect",
        "/api/history",
        "/api/history/export",
        "/api/history/tags",
        "/api/analytics",
        "/api/presets",
        "/api/autorules",
        "/api/rss",
        "/api/quarantine",
        "/api/timelines",
        "/api/adaptive",
        "/api/workflows",
        "/api/wrapped",
        "/api/wrapped.png",
        "/api/encode/preview",
        "/api/encode/compare",
    }
)
_READ_GET_PREFIXES = (
    "/js/",
    "/api/history/storyboard/",
    "/api/media/stream/",
    "/api/media/thumb/",
)
_ADMIN_EXACT = frozenset(
    {
        "/logout",
        "/api/ops",
        "/api/settings",
        "/api/webhooks",
        "/api/alerts",
        "/api/keys",
    }
)
_ADMIN_PREFIXES = (
    "/api/auth/",
    "/api/backup/",
    "/api/ops/",
    "/api/settings/",
    "/api/webhooks/",
    "/api/alerts/",
    "/api/keys/",
)
_POST_QUEUE_WRITE = frozenset(
    {
        "/api/queue/probe_url",
        "/api/queue/sort",
        "/api/queue/pause",
        "/api/queue/drain",
        "/api/queue/resume",
        "/api/queue/promote",
        "/api/queue/move",
        "/api/queue/preset",
        "/api/queue/configure",
        "/api/queue/remove",
        "/api/queue/clear_idle",
        "/api/queue/upload_aux",
    }
)
_POST_ENCODE_CONTROL = frozenset(
    {
        "/api/encode/pause",
        "/api/encode/resume",
        "/api/encode/cancel",
    }
)
_POST_STUDIO_WRITE = frozenset(
    {
        "/api/presets/activate",
        "/api/presets/save",
        "/api/presets/delete",
        "/api/studio/plan",
        "/api/adaptive/decide",
        "/api/history/tags",
        "/api/timelines/replay",
    }
)
_POST_WORKFLOW_WRITE = frozenset(
    {
        "/api/workflows/save",
        "/api/workflows/delete",
        "/api/workflows/dry_run",
        "/api/autorules/add",
        "/api/autorules/delete",
    }
)
_POST_ADMIN = frozenset(
    {
        "/api/rss/add",
        "/api/rss/delete",
        "/api/rss/toggle",
        "/api/rss/check",
        "/api/quarantine/replay",
        "/api/quarantine/clear",
        "/api/quarantine/replay_all",
        "/api/quarantine/clear_all",
    }
)

STORE_KEY = "api_keys"
MAX_KEYS = 32

_lock = threading.RLock()
_keys: dict[str, dict[str, Any]] = {}
_loaded = False


def is_enabled(state: Any = None) -> bool:
    from bot.utils.intel_settings import get_runtime_flag

    return bool(get_runtime_flag("rbac_enabled", False, state))


def _digest(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def reset_memory(*, clear_loaded: bool = True) -> None:
    global _loaded
    with _lock:
        _keys.clear()
        if clear_loaded:
            _loaded = False


def _ensure_loaded_locked() -> None:
    global _loaded
    if _loaded:
        return
    try:
        state, _ = local_db_utils._get_state_status()
        if state is None:
            from bot.utils import db_utils

            if not db_utils.is_mongo_store_active():
                return
        raw = local_db_utils.read_store(STORE_KEY, None)
        _loaded = True
        if isinstance(raw, dict):
            _keys.clear()
            for k, v in list(raw.items())[:MAX_KEYS]:
                if isinstance(k, str) and isinstance(v, dict):
                    _keys[k] = dict(v)
    except Exception as exc:  # noqa: BLE001
        import logging
        logging.getLogger(__name__).debug("Failed to load API keys: %s", exc)


def required_permission(method: str, path: str) -> str:
    """Map an HTTP route to its minimum RBAC permission (strict fail-closed)."""
    m = str(method or "").upper()
    p = str(path or "")
    if p in _ADMIN_EXACT or p.startswith(_ADMIN_PREFIXES):
        return "admin"
    if m == "GET":
        if p == "/api/overview":
            return "read_minimal"
        if p in _READ_GET_EXACT or p.startswith(_READ_GET_PREFIXES):
            return "read"
        return _DENY_PERMISSION
    if m == "POST":
        if p == "/api/queue/enqueue":
            return "enqueue"
        if p in _POST_QUEUE_WRITE:
            return "queue_write"
        if p in _POST_ENCODE_CONTROL:
            return "encode_control"
        if p in _POST_STUDIO_WRITE:
            return "studio_write"
        if p in _POST_WORKFLOW_WRITE:
            return "workflow_write"
        if p in _POST_ADMIN:
            return "admin"
        return _DENY_PERMISSION
    return _DENY_PERMISSION


def role_allows(role: str, permission: str) -> bool:
    if not permission or permission == _DENY_PERMISSION:
        return False
    perms = ROLES.get(role)
    if not perms:
        return False
    if "*" in perms:
        return True
    if permission == "read_minimal" and "read" in perms:
        return True
    return permission in perms


def is_key_active(key_id: str, *, now: float | None = None) -> bool:
    """Return True iff the key exists, is not revoked, and has not expired."""
    kid = str(key_id or "").strip()
    if not kid:
        return False
    ts = float(now if now is not None else time.time())
    with _lock:
        _ensure_loaded_locked()
        rec = _keys.get(kid)
        if not rec or rec.get("revoked"):
            return False
        exp = rec.get("expires_at")
        return not (exp is not None and ts >= float(exp))


def create_key(
    label: str,
    role: str = "viewer",
    *,
    ttl_days: int | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Create a scoped API key, persisting ONLY its SHA-256 hash. Returns raw token once."""
    clean_label = str(label or "").strip()
    if not re.fullmatch(r"[a-zA-Z0-9 _.@-]{1,48}", clean_label):
        raise ValueError("Label must be 1–48 safe characters")
    role_norm = str(role or "").strip().lower()
    if role_norm not in ROLES:
        raise ValueError(f"Role must be one of: {', '.join(ROLES)}")
    ts = float(now if now is not None else time.time())
    expires_at: float | None = None
    if ttl_days is not None:
        days = int(ttl_days)
        if not (1 <= days <= 3650):
            raise ValueError("ttl_days must be between 1 and 3650")
        expires_at = ts + days * 86400.0

    key_id = secrets.token_hex(6)
    secret = secrets.token_urlsafe(24)
    raw_token = f"enc_{key_id}_{secret}"
    record = {
        "id": key_id,
        "label": clean_label,
        "role": role_norm,
        "token_hash": _digest(raw_token),
        "created_at": round(ts, 1),
        "expires_at": round(expires_at, 1) if expires_at is not None else None,
        "last_used_at": None,
        "revoked": False,
    }
    with _lock:
        _ensure_loaded_locked()
        active_count = sum(1 for r in _keys.values() if not r.get("revoked"))
        if active_count >= MAX_KEYS:
            raise ValueError(f"Maximum {MAX_KEYS} active API keys")
        updated = dict(_keys)
        updated[key_id] = record
        if local_db_utils._commit(**{STORE_KEY: updated}) is False:
            raise RuntimeError("API key storage unavailable")
        _keys[key_id] = record
    return {
        "id": key_id,
        "label": clean_label,
        "role": role_norm,
        "token": raw_token,
        "expires_at": record["expires_at"],
    }


def verify_key(raw_token: str, *, now: float | None = None) -> dict[str, Any] | None:
    """Validate a scoped token in constant time. Returns role metadata or None."""
    if not isinstance(raw_token, str) or not raw_token.startswith("enc_"):
        return None
    parts = raw_token.split("_", 2)
    if len(parts) != 3 or not parts[1]:
        return None
    key_id = parts[1]
    hashed = _digest(raw_token)
    ts = float(now if now is not None else time.time())

    with _lock:
        _ensure_loaded_locked()
        rec = _keys.get(key_id)
        if not rec or rec.get("revoked"):
            return None
        exp = rec.get("expires_at")
        if exp is not None and ts >= float(exp):
            return None
        if not hmac.compare_digest(rec.get("token_hash", ""), hashed):
            return None
        rec["last_used_at"] = round(ts, 1)
        return {"id": rec["id"], "label": rec["label"], "role": rec["role"]}


def revoke_key(key_id: str) -> bool:
    kid = str(key_id or "").strip()
    with _lock:
        _ensure_loaded_locked()
        rec = _keys.get(kid)
        if not rec:
            return False
        updated = dict(_keys)
        updated[kid] = {**rec, "revoked": True}
        if local_db_utils._commit(**{STORE_KEY: updated}) is False:
            raise RuntimeError("API key storage unavailable")
        _keys[kid] = updated[kid]
    return True


def list_keys() -> list[dict[str, Any]]:
    with _lock:
        _ensure_loaded_locked()
        rows = [
            {k: v for k, v in rec.items() if k != "token_hash"}
            for rec in _keys.values()
        ]
    rows.sort(key=lambda r: r.get("created_at", 0), reverse=True)
    return rows


def snapshot() -> dict[str, Any]:
    return {
        "enabled": is_enabled(),
        "roles": {k: sorted(v) for k, v in ROLES.items()},
        "items": list_keys(),
        "max_keys": MAX_KEYS,
    }
