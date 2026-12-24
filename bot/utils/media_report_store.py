"""Read-only hydration for ordinary media reports and encoding workflows.

A transient backend failure must not masquerade as an empty saved collection.
This helper is deliberately scoped to non-authentication media stores.
"""
from typing import Any

from bot.utils import local_db_utils

_MEDIA_STORES = frozenset({"job_timelines", "history_manual_tags", "adaptive_calibration", "workflows"})


def read_media_store(name: str, default: Any = None) -> tuple[bool, Any]:
    """Return (configured, value); propagate errors from a configured backend."""
    if name not in _MEDIA_STORES:
        raise ValueError("Not a media report store")
    state, closed = local_db_utils._get_state_status()
    if state is not None:
        # Do not convert an error from the configured backend into empty data,
        # and retry remote hydration if startup MongoDB hydration failed.
        return True, local_db_utils.read_store(name, default)
    if closed:
        raise RuntimeError("Media report store is closed")
    from bot.utils import db_utils

    if db_utils.is_mongo_store_active():
        return True, db_utils.read_mongo_store(name, default)
    return False, default
