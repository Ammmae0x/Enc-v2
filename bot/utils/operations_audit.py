"""Bounded operational events with fixed summaries and opaque actors."""

import hashlib
import time
from collections import deque
from contextlib import contextmanager
from contextvars import ContextVar
from threading import Lock

_SUMMARIES = {
    "drain_on": "Drain enabled",
    "drain_off": "Drain released",
    "profile_applied": "Workflow or tuning profile applied",
    "config_imported": "Configuration backup restored",
    "bulk_queue_edit": "Bulk queue edit committed",
    "host_breaker_reset": "Host circuit breaker reset",
    "auto_recovery": "Automatic queue recovery scheduled",
}
_ROLES = {"owner", "admin", "operator", "viewer", "ingest", "worker"}
_ACTOR = ContextVar("operations_actor", default=("worker", "worker"))
_ROWS = deque(maxlen=200)
_LOCK = Lock()


@contextmanager
def actor_scope(actor, role):
    safe_role = role if isinstance(role, str) and role in _ROLES else "unknown"
    actor_id = hashlib.sha256(str(actor).encode()).hexdigest()[:16]
    token = _ACTOR.set((actor_id, safe_role))
    try:
        yield
    finally:
        _ACTOR.reset(token)


def record(action, *, count=None):
    if action not in _SUMMARIES:
        return
    actor, role = _ACTOR.get()
    row = {
        "timestamp": int(time.time()), "actor": actor, "role": role,
        "action": action, "summary": _SUMMARIES[action],
    }
    if type(count) is int and 0 <= count <= 100_000:
        row["count"] = count
    with _LOCK:
        _ROWS.appendleft(row)


def snapshot():
    with _LOCK:
        return [dict(row) for row in _ROWS]
