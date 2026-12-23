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
    "operator": frozenset(
        {"read", "queue_write", "encode_control", "studio_write", "workflow_write", "alerts_read"}
    ),
    "viewer": frozenset({"read"}),
    "ingest": frozenset({"read_minimal", "enqueue"}),
}

STORE_KEY = "api_keys"
MAX_KEYS = 32

_lock = threading.RLock()
_keys: dict[str, dict[str, Any]] = {}
_loaded = False


def is_enabled(state: Any = None) -> bool:
    if state is None:
        from bot.config import conf

        state = conf
    return bool(getattr(state, "rbac_enabled", False))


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
    _loaded = True
    try:
        state, _ = local_db_utils._get_state_status()
        if state is None:
            return
        raw = state.read(STORE_KEY, None)
        if isinstance(raw, dict):
            _keys.clear()
            for k, v in list(raw.items())[:MAX_KEYS]:
                if isinstance(k, str) and isinstance(v, dict):
                    _keys[k] = dict(v)
    except Exception as exc:  # noqa: BLE001
        import logging
        logging.getLogger(__name__).debug("Failed to load API keys: %s", exc)


def required_permission(method: str, path: str) -> str:
    """Map an HTTP route to its minimum RBAC permission."""
    if path.startswith(("/api/keys", "/api/auth/revoke")):
        return "admin"
    if path == "/api/queue/enqueue":
        return "enqueue"
    if path == "/api/overview" and method == "GET":
        return "read_minimal"
    if method == "GET":
        return "read"
    if path.startswith("/api/queue/"):
        return "queue_write"
    if path.startswith("/api/encode/"):
        return "encode_control"
    if path.startswith(("/api/presets/", "/api/studio/", "/api/adaptive/")):
        return "studio_write"
    if path.startswith(("/api/workflows/", "/api/autorules/")):
        return "workflow_write"
    return "admin"


def role_allows(role: str, permission: str) -> bool:
    perms = ROLES.get(role)
    if not perms:
        return False
    if "*" in perms:
        return True
    if permission == "read_minimal" and "read" in perms:
        return True
    return permission in perms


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
