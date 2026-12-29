"""Bounded per-job lifecycle timeline and replay metadata (opt-in, zero-overhead when off)."""

from __future__ import annotations

import hashlib
import json
import math
import threading
import time
from collections import OrderedDict
from itertools import islice
from typing import Any

from bot.utils import local_db_utils
from bot.utils.encode_ram_state import RAM_FIELDS

STAGES: tuple[str, ...] = (
    "queued",
    "workflow",
    "probed",
    "adaptive_decision",
    "downloaded",
    "encoded",
    "qa_checked",
    "delivered",
    "gallery",
    "failed",
)

MAX_JOBS = 120
MAX_EVENTS_PER_JOB = 16
MAX_STORE_BYTES = 256 * 1024  # 256 KiB hard cap (safe far below MongoDB 16 MiB BSON)
MAX_DETAIL_LEN = 160
STORE_KEY = "job_timelines"

_lock = threading.RLock()
_commit_lock = threading.Lock()
_jobs: OrderedDict[str, dict[str, Any]] = OrderedDict()
# Cache sizes only for rows created here with no externally mutable values.
# Entries restored from a backend (or with legacy non-scalar metadata) remain
# uncached and are measured every time. The cache contains no additional rows.
_owned_sizes: dict[str, tuple[dict[str, Any], int]] = {}
_loaded = False


def is_enabled(state: Any = None) -> bool:
    """Return True only when job_timeline_enabled is explicitly turned on."""
    if state is None:
        from bot.config import _bot, conf

        # Live settings are stored on _bot. Only fall back to the startup
        # configuration until the runtime flag has been initialized.
        return bool(getattr(_bot, "job_timeline_enabled", getattr(conf, "job_timeline_enabled", False)))
    return bool(getattr(state, "job_timeline_enabled", False))


def hash_ffmpeg_args(args: Any) -> str | None:
    """Return a compact 12-char SHA-256 fingerprint of FFmpeg args without storing secrets/paths."""
    if not args:
        return None
    if isinstance(args, (list, tuple)):
        raw = " ".join(str(x) for x in args)
    else:
        raw = str(args)
    if not raw.strip():
        return None
    return hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()[:12]


def _clean_float(val: Any, ndigits: int = 2) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(val)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(num):
        return None
    return round(num, ndigits)


def _clean_int(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        num = int(val)
    except (TypeError, ValueError, OverflowError):
        return None
    return num if num >= 0 else None


def _trim_store_locked(*, cacheable_id: str | None = None, use_cached: bool = False) -> None:
    while len(_jobs) > MAX_JOBS:
        removed, _ = _jobs.popitem(last=False)
        _owned_sizes.pop(removed, None)
    # The JSON array is two bracket bytes, plus records and a comma between
    # neighbours. Reuse unchanged *owned* row lengths only on non-persisting
    # event updates. Explicit trim, hydration and persistence remeasure all.
    previous = dict(_owned_sizes)
    _owned_sizes.clear()
    sizes = []
    for jid, record in _jobs.items():
        cached = previous.get(jid)
        owned = cached is not None and cached[0] is record
        size = (
            cached[1] if use_cached and owned
            else len(json.dumps(record, separators=(",", ":")).encode("utf-8"))
        )
        sizes.append(size)
        if owned or jid == cacheable_id:
            _owned_sizes[jid] = (record, size)
    if not sizes:
        return
    total = 2 + sum(sizes) + len(sizes) - 1
    for size in sizes:
        if total <= MAX_STORE_BYTES:
            break
        removed, _ = _jobs.popitem(last=False)
        _owned_sizes.pop(removed, None)
        total -= size + (1 if _jobs else 0)


def _normalize_loaded_row(row: dict[str, Any]) -> dict[str, Any]:
    """Repair malformed legacy containers without touching the backend row."""
    events = row.get("events")
    meta = row.get("meta")
    valid_events = (
        isinstance(events, list)
        and len(events) <= MAX_EVENTS_PER_JOB
        and all(isinstance(event, dict) for event in events)
    )
    if valid_events and isinstance(meta, dict):
        return row
    # Keep the newest valid events in chronological order. A corrupt legacy
    # list can be arbitrarily long, so never copy it in full while recovering.
    if not valid_events:
        latest = []
        if isinstance(events, (list, tuple)):
            for event in reversed(events):
                if isinstance(event, dict):
                    latest.append(event)
                    if len(latest) == MAX_EVENTS_PER_JOB:
                        break
        latest.reverse()
        events = latest
    return dict(row, events=events, meta=meta if isinstance(meta, dict) else {})


def _ensure_loaded_locked() -> bool:
    global _loaded
    if _loaded:
        return True
    try:
        from bot.utils.media_report_store import read_media_store

        configured, rows = read_media_store(STORE_KEY, None)
        if not configured:
            # In-memory-only mode; retry hydration if a backend appears later.
            return True
        if rows is not None and not isinstance(rows, list):
            raise ValueError("Invalid stored media collection")
        if rows is None:
            _loaded = True
            return True
        for row in rows[-MAX_JOBS:]:
            if isinstance(row, dict) and isinstance(row.get("job_id"), str) and row["job_id"]:
                _jobs[row["job_id"]] = _normalize_loaded_row(row)
                _owned_sizes.pop(row["job_id"], None)
        _trim_store_locked()
        _loaded = True
        return True
    except Exception as exc:  # noqa: BLE001 - timeline is strictly best-effort
        import logging
        logging.getLogger(__name__).debug("Failed to load job timelines: %s", exc)
        return False


def reset_memory(*, clear_loaded: bool = True) -> None:
    """Reset in-memory timeline cache (used by tests and cleanup)."""
    global _loaded
    with _lock:
        _jobs.clear()
        _owned_sizes.clear()
        if clear_loaded:
            _loaded = False


def _history_links(meta: dict[str, Any]) -> list[str]:
    """Keep older completed media linked even if a job has multiple passes."""
    if not isinstance(meta, dict):
        return []
    existing = meta.get("history_ids")
    ids = [hid for hid in existing if isinstance(hid, str) and hid] if isinstance(existing, list) else []
    latest = meta.get("history_id")
    if isinstance(latest, str) and latest not in ids:
        ids.append(latest)
    return list(dict.fromkeys(ids))[-MAX_EVENTS_PER_JOB:]


def _copy_timeline_meta(meta: dict[str, Any]) -> dict[str, Any]:
    copy = dict(meta) if isinstance(meta, dict) else {}
    if "history_ids" in copy:
        copy["history_ids"] = _history_links(copy)
    return copy


def record_event(
    job_id: str,
    stage: str,
    *,
    duration_ms: float | None = None,
    peak_ram_mb: float | None = None,
    avg_fps: float | None = None,
    ffmpeg_args: Any = None,
    ffmpeg_args_hash: str | None = None,
    detail: str | None = None,
    meta: dict[str, Any] | None = None,
    ts: float | None = None,
    enabled: bool | None = None,
    persist: bool = False,
) -> dict[str, Any] | None:
    """Record one lifecycle event. Zero-overhead no-op when job_timeline_enabled is False."""
    if enabled is None:
        enabled = is_enabled()
    if not enabled:
        return None
    jid = str(job_id or "").strip()[:64]
    if not jid:
        return None
    stage_norm = str(stage or "").strip().lower()
    if stage_norm not in STAGES:
        raise ValueError(f"Unsupported timeline stage: {stage_norm!r}")

    event_ts = _clean_float(ts if ts is not None else time.time(), 3)
    if event_ts is None:
        return None
    ev: dict[str, Any] = {
        "stage": stage_norm,
        "ts": event_ts,
    }
    dur_i = _clean_int(duration_ms)
    if dur_i is not None:
        ev["duration_ms"] = dur_i
    ram_f = _clean_float(peak_ram_mb, 1)
    if ram_f is not None and ram_f >= 0:
        ev["peak_ram_mb"] = ram_f
    fps_f = _clean_float(avg_fps, 2)
    if fps_f is not None and fps_f >= 0:
        ev["avg_fps"] = fps_f
    args_hash = ffmpeg_args_hash or hash_ffmpeg_args(ffmpeg_args)
    if isinstance(args_hash, str) and args_hash:
        ev["ffmpeg_args_hash"] = args_hash[:16]
    if detail:
        ev["detail"] = str(detail).strip()[:MAX_DETAIL_LEN]

    with _lock:
        if not _ensure_loaded_locked():
            return None
        entry = _jobs.get(jid)
        # Invalidate before mutation, even if the following serialization fails.
        cached = _owned_sizes.pop(jid, None)
        cacheable = entry is None or (cached is not None and cached[0] is entry)
        if entry is None:
            entry = {
                "job_id": jid,
                "created_at": ev["ts"],
                "updated_at": ev["ts"],
                "status": stage_norm,
                "meta": {},
                "events": [],
            }
            _jobs[jid] = entry
        else:
            _jobs.move_to_end(jid)
        entry["updated_at"] = ev["ts"]
        if not (stage_norm == "gallery" and entry.get("status") == "delivered"):
            entry["status"] = stage_norm
        if isinstance(meta, dict) and meta:
            if not isinstance(entry.get("meta"), dict):
                entry["meta"] = {}
            entry_meta = entry["meta"]
            history_id = meta.get("history_id")
            if isinstance(history_id, str) and history_id:
                history_id = history_id[:160]
                history_links = _history_links(entry_meta)
                history_links = [hid for hid in history_links if hid != history_id] + [history_id]
                entry_meta["history_ids"] = history_links[-MAX_EVENTS_PER_JOB:]
                entry_meta["history_id"] = history_id
                if stage_norm == "delivered":
                    ev["history_id"] = history_id
            for key in (
                "name",
                "preset",
                "crf",
                "codec",
                "height",
                "input_bytes",
                "output_bytes",
                "saved_pct",
                "source_chat",
                "source_msg",
                "adaptive_mode", "smart_skip_reason", "estimated_savings_pct", "content_complexity",
                "gallery_outcome",
                *RAM_FIELDS,
            ):
                if key in meta and meta[key] is not None:
                    val = meta[key]
                    if isinstance(val, str):
                        val = val[:160]
                    entry_meta[key] = val
        events = entry["events"]
        events.append(ev)
        if len(events) > MAX_EVENTS_PER_JOB:
            del events[:-MAX_EVENTS_PER_JOB]
        # Metadata may contain mutable legacy values that callers can still
        # change through their original references or a shallow snapshot.
        # Never reuse a byte count for those rows. History links are our own
        # list and copies are returned to readers.
        if cacheable:
            scalars = (str, int, float, bool, type(None))
            cacheable = all(
                (type(value) is list and all(type(hid) is str for hid in value))
                if key == "history_ids" else type(value) in scalars
                for key, value in (entry.get("meta") or {}).items()
            ) and all(type(value) in scalars for value in ev.values())
        _trim_store_locked(cacheable_id=jid if cacheable else None, use_cached=not persist)
        snapshot = dict(entry, events=[dict(event) for event in events], meta=_copy_timeline_meta(entry.get("meta") or {}))
    if persist:
        with _commit_lock:
            with _lock:
                rows = _snapshot_rows_locked()
            _persist_rows(rows)
    return snapshot


def _snapshot_rows_locked() -> list[dict[str, Any]]:
    return [
        dict(
            entry,
            events=[dict(event) for event in (entry.get("events") or ())],
            meta=_copy_timeline_meta(entry.get("meta") or {}),
        )
        for entry in _jobs.values()
    ]


def _persist_rows(rows: list[dict[str, Any]]) -> bool:
    try:
        return local_db_utils._commit(**{STORE_KEY: rows}) is not False
    except Exception:  # noqa: BLE001
        return False


def _persist_locked() -> bool:
    return _persist_rows(_snapshot_rows_locked())


def flush() -> bool:
    """Persist current bounded timeline store if enabled."""
    if not is_enabled():
        return False
    with _commit_lock:
        with _lock:
            if not _ensure_loaded_locked():
                return False
            _trim_store_locked()
            rows = _snapshot_rows_locked()
        return _persist_rows(rows)


def _find_timeline_locked(target: str) -> dict[str, Any] | None:
    row = _jobs.get(target)
    if row is None:
        # Exact delivery receipts outlive missing/stale legacy link
        # metadata. Keep the newest metadata-only match as a fallback
        # (for aged-out events), but prefer a retained delivery receipt.
        for item in reversed(_jobs.values()):
            if any(
                event.get("stage") == "delivered" and event.get("history_id") == target
                for event in item.get("events") or ()
                if isinstance(event, dict)
            ):
                row = item
                break
            if row is None and target in _history_links(item.get("meta") or {}):
                row = item
    return row


def get_timeline(job_id: str) -> dict[str, Any] | None:
    """Return a copy of one job's timeline by job_id or linked history_id."""
    target = str(job_id or "").strip()
    if not target:
        return None
    with _lock:
        _ensure_loaded_locked()
        row = _find_timeline_locked(target)
        if row is None:
            return None
        return {
            **row,
            "meta": _copy_timeline_meta(row.get("meta") or {}),
            "events": [dict(e) for e in (row.get("events") or ())],
        }


def list_timelines(limit: int = 40) -> list[dict[str, Any]]:
    """Return most-recently-updated bounded job timelines."""
    cap = max(1, min(int(limit or 40), MAX_JOBS))
    with _lock:
        _ensure_loaded_locked()
        items = list(_jobs.values())[-cap:]
        items.reverse()
        return [
            {
                **row,
                "meta": _copy_timeline_meta(row.get("meta") or {}),
                "events": [dict(e) for e in (row.get("events") or ())],
            }
            for row in items
        ]


def build_replay_spec(
    job_id: str,
    *,
    preset: str | None = None,
    crf: float | None = None,
    history_record: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a validated 1-click replay specification from a timeline or history record."""
    tl = get_timeline(job_id)
    meta = dict((tl or {}).get("meta") or {})
    if isinstance(history_record, dict):
        for key in ("name", "preset", "crf", "codec", "source_chat", "source_msg"):
            if key not in meta and history_record.get(key) is not None:
                meta[key] = history_record[key]
    if not meta:
        raise KeyError("Timeline or history record not found")

    chosen_preset = (
        str(preset).strip().lower()[:48]
        if preset is not None and str(preset).strip()
        else str(meta.get("preset") or "").strip().lower()[:48] or None
    )
    chosen_crf: float | None = None
    if crf is not None and str(crf).strip() != "":
        val = _clean_float(crf, 1)
        if val is None or not (0.0 <= val <= 51.0):
            raise ValueError("CRF must be between 0 and 51")
        chosen_crf = val
    elif meta.get("crf") is not None:
        val = _clean_float(meta.get("crf"), 1)
        if val is not None and 0.0 <= val <= 51.0:
            chosen_crf = val

    return {
        "job_id": str(job_id),
        "name": str(meta.get("name") or "media")[:160],
        "preset": chosen_preset,
        "crf": chosen_crf,
        "source_chat": meta.get("source_chat"),
        "source_msg": meta.get("source_msg"),
        "has_telegram_source": bool(meta.get("source_chat") and meta.get("source_msg")),
    }


def _report_json_safe(value: Any) -> Any:
    """Project non-finite legacy measurements as JSON null, without editing storage."""
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, dict):
        return {key: _report_json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_report_json_safe(item) for item in value]
    return value


def _report_timeline_row_locked(row: dict[str, Any]) -> dict[str, Any]:
    # Sanitize directly from the protected row instead of retaining a second
    # full list of event dictionaries alongside the JSON-safe projection.
    return _report_json_safe({
        **row,
        "meta": _copy_timeline_meta(row.get("meta") or {}),
        "events": row.get("events") or (),
    })


def snapshot(limit: int = 40, *, job_id: str | None = None) -> dict[str, Any]:
    """Dashboard projection for /api/timelines, optionally one retained job."""
    enabled = is_enabled()
    available = True
    items = []
    if enabled:
        with _lock:
            available = _ensure_loaded_locked()
            if available:
                if job_id is None:
                    cap = max(1, min(int(limit or 40), MAX_JOBS))
                    items = [
                        _report_timeline_row_locked(row)
                        for row in islice(reversed(_jobs.values()), cap)
                    ]
                elif job_id and len(job_id) <= 64:
                    target = str(job_id).strip()
                    row = _find_timeline_locked(target) if target else None
                    if row is not None:
                        items = [_report_timeline_row_locked(row)]
    return {
        "enabled": enabled,
        "available": available,
        "stages": list(STAGES),
        "max_jobs": MAX_JOBS,
        "max_events_per_job": MAX_EVENTS_PER_JOB,
        "items": items,
    }
