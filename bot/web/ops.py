"""Modular projections and validated operations for presets, autorules, history, quarantine, ops, and backups."""

from __future__ import annotations

import asyncio
import csv
import gzip
import hashlib
import io
import json
import math
import secrets
import threading
import time
from array import array
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from statistics import mean
from typing import Any

from aiohttp import web

from bot import botStartTime
from bot.config import _bot, conf
from bot.utils import (
    autorule_utils,
    backup_utils,
    db_utils,
    history_utils,
    log_utils,
    os_utils,
    preset_utils,
    quarantine_utils,
)
from bot.utils.file_io import file_io
from bot.utils.smart_ops import benchmarks
from bot.utils.time_utils import get_display_tz
from bot.workers.auto import maintenance

from .ops_backup import (
    _decode_backup,
    _parse_finite_json_float,
    _read_part_bounded,
    _reject_non_finite_json,
    build_gzip_backup,
    build_gzip_backup_with_warnings,
    restore_upload,
)
from .ops_catalog import (
    autorule_action,
    autorules_snapshot,
    preset_action,
    presets_snapshot,
    quarantine_action,
    quarantine_snapshot,
)
from .ops_history import (
    _build_lifetime_summary,
    _csv_safe_cell,
    _daily_completed,
    _daily_utc_floor,
    _filter_sort_history,
    _history_display_value,
    _legacy_saved_pct,
    _measured_saved_pct,
    _overview_daily_signature,
    _saved_pct,
    daily_series,
    history_export_csv,
    history_snapshot,
    overview_daily_series,
    today_summary,
)
from .ops_queue import (
    _extract_entry_host,
    _parse_optional_mb_bound,
    bulk_remove_queue,
    dedup_queue_now,
    pause_after_current_action,
)

_last_backup_at: str | None = None
_last_cleanup_at: str | None = None


class APIError(Exception):
    """Structured API error carrying a UTF-8 safe JSON message and HTTP status."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message = str(message)
        self.status = int(status)


def _finite_float(val: Any) -> float | None:
    if isinstance(val, bool) or val is None:
        return None
    try:
        num = float(val)
    except (TypeError, ValueError, OverflowError):
        return None
    return num if math.isfinite(num) else None


def _nonneg_int(val: Any) -> int:
    if isinstance(val, bool) or val is None:
        return 0
    try:
        return max(0, int(val))
    except (TypeError, ValueError, OverflowError):
        return 0


def active_preset_info(loaded=None) -> dict[str, Any]:
    cmd = preset_utils.get_active_ffmpeg_command().strip()
    summary = preset_utils.summarize_preset_command(cmd)
    if loaded is None:
        matched = preset_utils.find_matching_preset_name(cmd)
    else:
        matched = next(
            (name for name, entry in loaded.items() if entry["command"].strip() == cmd),
            None,
        )
    return {"name": matched, "command": cmd, "summary": summary}


HISTORY_CSV_COLUMNS = (
    "name",
    "preset",
    "codec",
    "category",
    "input_bytes",
    "output_bytes",
    "saved_pct",
    "ssim",
    "encode_seconds",
    "media_seconds",
    "remuxed",
    "fallback",
    "timestamp",
)


_CSV_FORMULA_TRIGGERS = ("=", "+", "-", "@")
_CSV_LEADING_STRIP = " \t\r\n\x0b\x0c\ufeff\u2028\u2029\x00\x01\x02\x03\x04\x05\x06\x07\x08\x0e\x0f\x10\x11\x12\x13\x14\x15\x16\x17\x18\x19\x1a\x1b\x1c\x1d\x1e\x1f"


@dataclass(frozen=True, slots=True)
class _OverviewDailyCache:
    key: tuple
    computed_at: float
    next_future: float
    series: tuple[dict[str, Any], ...]


_overview_daily_cache: _OverviewDailyCache | None = None
_overview_daily_lock = threading.Lock()


def live_logs_since(
    since_seq: int = 0, limit: int = 100
) -> tuple[list[dict[str, Any]], int]:
    entries = log_utils.get_recent_live_logs(limit=limit, since_seq=since_seq)
    # Advance only to a message included in this snapshot. A concurrent
    # logger can append a newer sequence after get_recent_live_logs returns.
    seq = int(entries[-1]["seq"]) if entries else since_seq
    return entries, seq


def _failure_store_snapshot(records) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Count the retained store; keep the per-job dashboard projection bounded."""
    from bot.workers.auto.transcode_retry import (
        _failed_record_timestamp,
        failure_playbook,
    )

    # Freeze only references, not job payloads. ops_snapshot runs in a worker
    # thread while the queue worker may append or remove failure records.
    rows = tuple(records or ())
    recent: list[dict[str, Any]] = []
    counts: dict[str, int] = {}
    excluded = 0
    for row in reversed(rows):
        if not isinstance(row, dict) or row.get("err_type") in ("CANCELLED", "SHUTDOWN"):
            excluded += 1
            continue
        playbook = failure_playbook(row)
        category = playbook["recovery_category"]
        counts[category] = counts.get(category, 0) + 1
        if len(recent) < 12:
            recent.append({"name": str(row.get("name") or "Job")[:160],
                           "timestamp": _failed_record_timestamp(row.get("timestamp")), **playbook})
    return recent, {"total": len(rows), "actionable": len(rows) - excluded,
                    "excluded": excluded, "by_recovery_category": counts}


def ops_snapshot() -> dict[str, Any]:
    maint_delivery = maintenance.last_delivery()
    maint_iso = maint_delivery.isoformat() if maint_delivery is not None else None
    candidates = [ts for ts in (maint_iso, _last_backup_at) if ts]
    last_backup = max(candidates) if candidates else None
    # Derive both the cursor and counts from the actual retained snapshots.
    # A logging thread may append or clear the ring between independent reads.
    live_logs, log_seq = live_logs_since(0, limit=250)
    error_logs = log_utils.get_recent_error_logs(limit=100)
    from bot.utils.host_telemetry import get_host_health_snapshot
    failures, failure_store = _failure_store_snapshot(_bot.failed_jobs)
    return {
        "recent_failures": failures,
        "failure_store": failure_store,
        "errors": list(reversed(error_logs[-50:])),
        "error_count": len(error_logs),
        "logs": live_logs,
        "log_count": len(live_logs),
        "log_seq": log_seq,
        "quarantine_count": quarantine_utils.held_count(),
        "uptime_seconds": round(max(0.0, time.time() - botStartTime), 1),
        "active_preset": active_preset_info(),
        "last_backup_at": last_backup,
        "last_cleanup_at": _last_cleanup_at,
        "db_mode": "MongoDB"
        if getattr(conf, "DATABASE_URL", None)
        else "SQLite / Local",
        "host_health": get_host_health_snapshot(),
    }


async def ops_action(action: str, data: dict[str, Any]) -> dict[str, Any]:
    global _last_cleanup_at
    if action == "clear_errors":
        log_utils.clear_error_ring()
        return {"ok": True}

    if action == "clear_logs":
        log_utils.clear_live_log_ring()
        return {"ok": True}

    if action == "cleanup":
        if maintenance._cleanup_lock.locked():
            raise APIError("Workspace cleanup is already running", 409)
        async with maintenance._cleanup_lock:
            count, size = await file_io(
                os_utils.clean_inactive_workspace_dirs,
                preserve_journal=True,
                min_age=3600,
            )
            extra, more = await file_io(os_utils.cleanup_safe_temp_files, 3600.0)
        total_files = int(count) + int(extra)
        total_bytes = int(size) + int(more)
        _last_cleanup_at = datetime.now(UTC).isoformat()
        return {
            "ok": True,
            "files_removed": total_files,
            "reclaimed_mb": round(total_bytes / 1048576, 2),
            "reclaimed_bytes": total_bytes,
        }

    if action == "memory/reclaim":
        from bot.utils.telemetry import reclaim_memory

        res = await asyncio.to_thread(reclaim_memory, "dashboard_ops")
        return {"ok": True, **res}

    if action == "tracemalloc":
        from bot.utils.memory_forensics import (
            snapshot_tracemalloc,
            start_tracemalloc,
            stop_tracemalloc,
        )

        sub = str(data.get("action") or "").strip().lower()
        if sub == "start":
            nframe = data.get("nframe", 5)
            ttl_s = data.get("ttl_s", 600.0)
            return await asyncio.to_thread(
                start_tracemalloc, nframe=nframe, ttl_s=ttl_s
            )
        if sub == "snapshot":
            top = data.get("top", 20)
            return await asyncio.to_thread(snapshot_tracemalloc, top=top)
        if sub == "stop":
            return await asyncio.to_thread(stop_tracemalloc)
        raise APIError("action must be 'start', 'snapshot', or 'stop'", 400)

    raise web.HTTPNotFound()


_MAX_BACKUP = 8 << 20
_RESTORE_MULTIPART_RESERVE = 4096
_RESTORE_CHUNK_BYTES = 65536


_delete_reviews: dict[str, tuple[float, tuple]] = {}
_preview_clock = time.monotonic

__all__ = [
    "UTC",
    "APIError",
    "Any",
    "_OverviewDailyCache",
    "_bot",
    "_build_lifetime_summary",
    "_csv_safe_cell",
    "_daily_completed",
    "_daily_utc_floor",
    "_decode_backup",
    "_extract_entry_host",
    "_filter_sort_history",
    "_finite_float",
    "_history_display_value",
    "_legacy_saved_pct",
    "_measured_saved_pct",
    "_nonneg_int",
    "_overview_daily_signature",
    "_parse_finite_json_float",
    "_parse_optional_mb_bound",
    "_read_part_bounded",
    "_reject_non_finite_json",
    "_saved_pct",
    "active_preset_info",
    "array",
    "asyncio",
    "autorule_action",
    "autorule_utils",
    "autorules_snapshot",
    "backup_utils",
    "benchmarks",
    "botStartTime",
    "build_gzip_backup",
    "build_gzip_backup_with_warnings",
    "bulk_remove_queue",
    "conf",
    "csv",
    "daily_series",
    "dataclass",
    "datetime",
    "db_utils",
    "dedup_queue_now",
    "file_io",
    "get_display_tz",
    "gzip",
    "hashlib",
    "history_export_csv",
    "history_snapshot",
    "history_utils",
    "io",
    "json",
    "live_logs_since",
    "log_utils",
    "maintenance",
    "math",
    "mean",
    "ops_action",
    "ops_snapshot",
    "os_utils",
    "overview_daily_series",
    "pause_after_current_action",
    "preset_action",
    "preset_utils",
    "presets_snapshot",
    "quarantine_action",
    "quarantine_snapshot",
    "quarantine_utils",
    "restore_upload",
    "secrets",
    "threading",
    "time",
    "timedelta",
    "today_summary",
    "web",
]
