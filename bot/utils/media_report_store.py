"""Hydrate ordinary media report stores using the existing local state backend."""
from typing import Any

from bot.utils import local_db_utils

_MEDIA_STORES = frozenset({"job_timelines", "history_manual_tags", "adaptive_calibration", "workflows"})


def read_media_store(name: str, default: Any = None) -> tuple[bool, Any]:
    if name not in _MEDIA_STORES:
        raise ValueError("Not a media report store")
    state, closed = local_db_utils._get_state_status()
    if state is not None:
        # Do not convert an error from the configured backend into empty data.
        return True, state.read(name, default)
    if closed:
        raise RuntimeError("Media report store is closed")
    return False, default
