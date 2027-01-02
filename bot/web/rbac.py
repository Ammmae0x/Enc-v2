"""Optional RBAC roles and SHA-256 hashed scoped API keys (zero overhead when off)."""

from __future__ import annotations

import hashlib
import hmac
import logging
import re
import secrets
import threading
import time
from collections.abc import Mapping
from types import MappingProxyType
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
        "/api/ops/memory",
        "/api/ops/memory/reclaim",
        "/api/ops/tracemalloc",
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
        "/api/queue/dedup",
        "/api/queue/bulk_remove",
        "/api/queue/bulk",
        "/api/queue/pause",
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
        "/api/queue/pause_after_current",
    }
)
_POST_STUDIO_WRITE = frozenset(
    {
        "/api/presets/activate",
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
        "/api/presets/save",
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

# _lock protects only fast in-memory swaps (never held across SQLite/Mongo I/O).
# _write_lock serializes create/revoke commits; _load_lock serializes hydration.
_lock = threading.RLock()
_write_lock = threading.Lock()
_load_lock = threading.Lock()
_keys: dict[str, dict[str, Any]] = {}
_snapshot: Mapping[str, Mapping[str, Any]] = MappingProxyType({})
_last_used: dict[str, float] = {}
_loaded = False
_log = logging.getLogger(__name__)


def is_enabled(state: Any = None) -> bool:
    from bot.utils.intel_settings import get_runtime_flag

    return bool(get_runtime_flag("rbac_enabled", False, state))


def is_snapshot_ready() -> bool:
    """Return True when the lock-free immutable key snapshot is hydrated."""
    return _loaded


def _digest(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _is_record_active(rec: Mapping[str, Any], ts: float) -> bool:
    if rec.get("revoked"):
        return False
    exp = rec.get("expires_at")
    if exp is not None:
        try:
            if ts >= float(exp):
                return False
        except (TypeError, ValueError):
            return False
    return True


def _prune_for_storage(
    records: Mapping[str, Any], *, now: float
) -> dict[str, dict[str, Any]]:
    """Keep up to MAX_KEYS records, always prioritizing active keys over oldest revoked/expired keys."""
    active: list[tuple[str, dict[str, Any]]] = []
    inactive: list[tuple[str, dict[str, Any]]] = []
    for k, v in records.items():
        if not isinstance(k, str) or not isinstance(v, dict):
            continue
        rec = dict(v)
        if _is_record_active(rec, now):
            active.append((k, rec))
        else:
            inactive.append((k, rec))

    def _sort_key(item: tuple[str, dict[str, Any]]) -> float:
        try:
            return float(item[1].get("created_at") or 0.0)
        except (TypeError, ValueError):
            return 0.0

    active.sort(key=_sort_key, reverse=True)
    inactive.sort(key=_sort_key, reverse=True)
    kept = active[:MAX_KEYS]
    remaining = MAX_KEYS - len(kept)
    if remaining > 0:
        kept.extend(inactive[:remaining])
    return {k: rec for k, rec in kept}


def _publish_snapshot_locked() -> None:
    global _snapshot
    _snapshot = MappingProxyType(
        {k: MappingProxyType(dict(v)) for k, v in _keys.items()}
    )
    stale = [k for k in list(_last_used) if k not in _keys]
    for k in stale:
        _last_used.pop(k, None)


def reset_memory(*, clear_loaded: bool = True) -> None:
    global _loaded
    with _lock:
        _keys.clear()
        _last_used.clear()
        _publish_snapshot_locked()
        if clear_loaded:
            _loaded = False


def _ensure_loaded() -> bool:
    """Hydrate API keys from SQLite/Mongo without holding `_lock` across I/O.

    Returns False on transient backend errors and leaves `_loaded = False` so the
    next call retries instead of overwriting persisted keys with an empty cache.
    """
    global _loaded
    if _loaded:
        return True
    with _load_lock:
        if _loaded:
            return True
        try:
            state, closed = local_db_utils._get_state_status()
            if closed:
                return False
            if state is None:
                from bot.utils import db_utils

                if not db_utils.is_mongo_store_active():
                    return True
            raw = local_db_utils.read_store(STORE_KEY, None)
        except Exception as exc:  # noqa: BLE001
            _log.warning("Failed to load API keys: %s", exc)
            return False
        now_ts = time.time()
        with _lock:
            if isinstance(raw, dict):
                _keys.clear()
                _keys.update(_prune_for_storage(raw, now=now_ts))
            _publish_snapshot_locked()
            _loaded = True
        return True


def required_permission(method: str, path: str) -> str:
    """Map an HTTP route to its minimum RBAC permission (strict fail-closed)."""
    m = str(method or "").upper()
    p = str(path or "")
    if m not in ("GET", "HEAD", "POST"):
        return _DENY_PERMISSION
    if m in ("GET", "HEAD") and p == "/api/ops/host_health":
        return "read"
    if p in (
        "/api/settings/backup",
        "/api/settings/restore",
        "/api/settings/source-access",
        "/api/settings/source-sessions",
    ) or p.startswith("/api/settings/source-sessions/"):
        return "owner"
    if m == "POST" and p in (
        "/api/ops/drain",
        "/api/queue/drain",
        "/api/keys/create",
        "/api/keys/revoke",
    ):
        return "owner"
    if p in _ADMIN_EXACT or p.startswith(_ADMIN_PREFIXES):
        return "admin"
    if m in ("GET", "HEAD"):
        if p == "/api/overview":
            return "read_minimal"
        if p in _READ_GET_EXACT or p.startswith(_READ_GET_PREFIXES):
            return "read"
        return _DENY_PERMISSION
    if m == "POST":
        if p.startswith("/api/queue/") and p.endswith("/reconcile"):
            return "owner"
        if p in ("/api/queue/enqueue", "/api/queue/enqueue_bulk"):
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
    if permission == "owner":
        return role == "owner"
    if "*" in perms:
        return True
    if permission == "read_minimal" and "read" in perms:
        return True
    return permission in perms


def is_key_active(key_id: str, *, now: float | None = None) -> bool:
    """Return True iff the key exists, is not revoked, and has not expired (lock-free when hydrated)."""
    kid = str(key_id or "").strip()
    if not kid:
        return False
    if not _loaded and not _ensure_loaded():
        return False
    rec = _snapshot.get(kid)
    if not rec:
        return False
    ts = float(now if now is not None else time.time())
    return _is_record_active(rec, ts)


def create_key(
    label: str,
    role: str = "viewer",
    *,
    ttl_days: int | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Create a scoped API key, persisting ONLY its SHA-256 hash. Returns raw token once."""
    if not isinstance(label, str):
        raise ValueError("Label must be a string")  # noqa: TRY004
    clean_label = label.strip()
    if not re.fullmatch(r"[a-zA-Z0-9 _.@-]{1,48}", clean_label):
        raise ValueError("Label must be 1–48 safe characters")
    if not isinstance(role, str):
        raise ValueError(f"Role must be one of: {', '.join(ROLES)}")  # noqa: TRY004
    role_norm = role.strip().lower()
    if role_norm not in ROLES:
        raise ValueError(f"Role must be one of: {', '.join(ROLES)}")
    ts = float(now if now is not None else time.time())
    expires_at: float | None = None
    if ttl_days is not None:
        if isinstance(ttl_days, bool) or not isinstance(ttl_days, int):
            raise ValueError("ttl_days must be an integer between 1 and 3650")
        if not (1 <= ttl_days <= 3650):
            raise ValueError("ttl_days must be between 1 and 3650")
        expires_at = ts + ttl_days * 86400.0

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
    with _write_lock:
        if not _ensure_loaded():
            raise RuntimeError("API key storage unavailable")
        with _lock:
            current = dict(_keys)
        active_count = sum(1 for r in current.values() if _is_record_active(r, ts))
        if active_count >= MAX_KEYS:
            raise ValueError(f"Maximum {MAX_KEYS} active API keys")
        current[key_id] = record
        pruned = _prune_for_storage(current, now=ts)
        if local_db_utils._commit(**{STORE_KEY: pruned}) is False:
            raise RuntimeError("API key storage unavailable")
        with _lock:
            _keys.clear()
            _keys.update(pruned)
            _publish_snapshot_locked()
    return {
        "id": key_id,
        "label": clean_label,
        "role": role_norm,
        "token": raw_token,
        "expires_at": record["expires_at"],
    }


def verify_key(raw_token: str, *, now: float | None = None) -> dict[str, Any] | None:
    """Validate a scoped token in constant time without lock contention on the event loop."""
    if not isinstance(raw_token, str) or not raw_token.startswith("enc_"):
        return None
    parts = raw_token.split("_", 2)
    if len(parts) != 3 or not parts[1]:
        return None
    key_id = parts[1]
    hashed = _digest(raw_token)
    ts = float(now if now is not None else time.time())

    if not _loaded and not _ensure_loaded():
        return None
    rec = _snapshot.get(key_id)
    if not rec or not _is_record_active(rec, ts):
        return None
    if not hmac.compare_digest(rec.get("token_hash", ""), hashed):
        return None
    _last_used[key_id] = round(ts, 1)
    return {"id": rec["id"], "label": rec["label"], "role": rec["role"]}


def revoke_key(key_id: str) -> bool:
    kid = str(key_id or "").strip()
    with _write_lock:
        if not _ensure_loaded():
            raise RuntimeError("API key storage unavailable")
        with _lock:
            rec = _keys.get(kid)
            if not rec:
                return False
            updated = dict(_keys)
            updated[kid] = {**rec, "revoked": True}
        pruned = _prune_for_storage(updated, now=time.time())
        if local_db_utils._commit(**{STORE_KEY: pruned}) is False:
            raise RuntimeError("API key storage unavailable")
        with _lock:
            _keys.clear()
            _keys.update(pruned)
            _publish_snapshot_locked()
    return True


def list_keys() -> list[dict[str, Any]]:
    if not _loaded and not _ensure_loaded():
        raise RuntimeError("API key storage unavailable")
    snap = _snapshot
    rows = []
    for kid, rec in snap.items():
        row = {k: v for k, v in rec.items() if k != "token_hash"}
        last_used = _last_used.get(kid)
        if last_used is not None:
            row["last_used_at"] = last_used
        rows.append(row)
    rows.sort(key=lambda r: r.get("created_at", 0), reverse=True)
    return rows


def snapshot() -> dict[str, Any]:
    return {
        "enabled": is_enabled(),
        "roles": {k: sorted(v) for k, v in ROLES.items()},
        "items": list_keys(),
        "max_keys": MAX_KEYS,
    }
