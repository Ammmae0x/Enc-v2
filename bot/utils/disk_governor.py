"""Disk admission and conservative reclamation of owned ephemeral artifacts."""

import asyncio

from bot.utils.file_io import file_io
from bot.utils.os_utils import get_disk_guard_status

_reclaim_lock = asyncio.Lock()


def minimum_free_gib():
    from bot.config import _bot, conf

    override = getattr(_bot, "disk_min_free_mb", 0)
    return override / 1024 if override else float(getattr(conf, "DISK_MIN_FREE_GB", 2.0) or 0.0)


def headroom():
    """Check the media and SQLite workspace mounts without scanning contents."""
    floor = minimum_free_gib()
    disks = [
        get_disk_guard_status(path, floor, include_folders=False)
        for path in (".", "downloads", "encode", "temp")
    ]
    return {
        "free_bytes": min(disk["free_bytes"] for disk in disks),
        "minimum_mb": round(floor * 1024),
        "ok": all(disk["ok"] for disk in disks),
    }


async def reclaim_if_low(
    path, required_gib, *, active_qid=None, status_fn=get_disk_guard_status, observed=None,
):
    """Run bounded eviction only after admission sees disk pressure."""
    from bot.utils.os_utils import check_disk_guard_fast, cleanup_safe_temp_files
    from bot.workers.downloaders.dl_helpers import prefetch_manager

    async def read():
        return await check_disk_guard_fast(status_fn, path=path, min_free_gb=required_gib)

    status = observed if observed is not None else await read()
    if status["ok"] and status["free_gb"] >= required_gib:
        return status
    concurrent = _reclaim_lock.locked()
    async with _reclaim_lock:
        if concurrent:
            status = await read()
            if status["ok"] and status["free_gb"] >= required_gib:
                return status
        try:
            expired = await file_io(prefetch_manager.evict_expired, active_qid=active_qid)
            stale, _ = await file_io(
                prefetch_manager.cleanup_orphaned_staging_files, min_age=86400, max_entries=256,
            )
            orphaned, _ = await file_io(cleanup_safe_temp_files, 86400, max_entries=256)
        except OSError:
            # A failed eviction never turns a low-space result into admission.
            return status
        return await read() if expired or stale or orphaned else status
