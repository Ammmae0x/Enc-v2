"""Persistent encode history and cumulative compression ledger (/history, /estats)."""

from __future__ import annotations

import math
import os
import threading
import time
from collections.abc import Iterable
from datetime import UTC, date, datetime, timedelta
from itertools import islice, repeat
from typing import Any

from bot import LOGS, asyncio
from bot.config import _bot, conf
from bot.utils.bot_utils import hbs, time_formatter
from bot.utils.db_utils import save2db2
from bot.utils.file_io import await_worker_completion
from bot.utils.time_utils import get_display_tz
from bot.utils.ui_utils import expandable_quote, html_escape

DEFAULT_MAX_HISTORY_RECORDS = 2000
MIN_HISTORY_RECORDS = 200
MAX_HISTORY_RECORDS_LIMIT = 10000
MAX_DAILY_HISTORY_DAYS = 90
MAX_SEEN_UNIQUE_IDS = 5000
MAX_SPEED_EWMA_KEYS = 128
_SPEED_EWMA_ALPHA = 0.25
_history_lock: tuple[Any, asyncio.Lock] | None = None
_history_thread_lock = threading.RLock()


def resolve_max_history_records(raw: Any = None) -> int:
    """Parse and clamp MAX_HISTORY_RECORDS to [200, 10000], falling back to 2000."""
    if raw is None or isinstance(raw, bool):
        return DEFAULT_MAX_HISTORY_RECORDS
    text = str(raw).strip()
    if not text:
        return DEFAULT_MAX_HISTORY_RECORDS
    try:
        value = int(text)
    except (ValueError, TypeError, OverflowError):
        return DEFAULT_MAX_HISTORY_RECORDS
    return max(MIN_HISTORY_RECORDS, min(MAX_HISTORY_RECORDS_LIMIT, value))


MAX_HISTORY_RECORDS = resolve_max_history_records(
    os.environ["MAX_HISTORY_RECORDS"]
    if "MAX_HISTORY_RECORDS" in os.environ
    else getattr(conf, "MAX_HISTORY_RECORDS", DEFAULT_MAX_HISTORY_RECORDS)
)


def get_max_history_records() -> int:
    """Return the active history retention limit (clamped >= 1 for runtime overrides)."""
    try:
        val = int(MAX_HISTORY_RECORDS)
    except (ValueError, TypeError, OverflowError):
        return DEFAULT_MAX_HISTORY_RECORDS
    return max(1, val)


def _normalize_day_key(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if len(text) != 10:
        return None
    try:
        date.fromisoformat(text)
    except ValueError:
        return None
    return text


def parse_history_timestamp(raw: Any, *, tz=None) -> float | None:
    """Accept epoch seconds or legacy ISO dates without rewriting history rows.

    An ISO timestamp with an offset is absolute. A legacy naive ISO string
    is interpreted in the project's configured display timezone.
    """
    if raw is None or isinstance(raw, bool):
        return None
    value = _parse_finite_float(raw)
    if value is None and isinstance(raw, str):
        try:
            dt = datetime.fromisoformat(raw.strip())
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=tz if tz is not None else get_display_tz())
            value = dt.timestamp()
        except (OSError, OverflowError, ValueError):
            return None
    return value if value is not None and math.isfinite(value) and value > 0 else None


def day_key_for_timestamp(ts: Any = None) -> str | None:
    """Convert a valid history timestamp to a date in the configured display timezone."""
    tz = get_display_tz()
    val = parse_history_timestamp(ts, tz=tz)
    if val is None:
        return None
    try:
        return datetime.fromtimestamp(val, tz=tz).date().isoformat()
    except (OSError, OverflowError, ValueError):
        return None


def prune_daily_history(
    daily_history: dict[Any, Any],
    *,
    now_ts: float | None = None,
    keep_days: int = MAX_DAILY_HISTORY_DAYS,
) -> dict[str, dict[str, int]]:
    """Normalize daily_history entries and prune to the most recent `keep_days` calendar days."""
    tz = get_display_tz()
    ref_dt = (
        datetime.fromtimestamp(now_ts, tz=tz)
        if now_ts is not None
        else datetime.now(tz)
    )
    span = max(1, int(keep_days))
    cutoff = (ref_dt.date() - timedelta(days=span - 1)).isoformat()
    latest = ref_dt.date().isoformat()
    cleaned: dict[str, dict[str, int]] = {}
    for raw_k, raw_v in daily_history.items():
        key = _normalize_day_key(raw_k)
        # Future-dated legacy rollups must not displace legitimate retained days.
        if not key or not isinstance(raw_v, dict) or not cutoff <= key <= latest:
            continue
        cleaned[key] = {
            "jobs": _coerce_nonneg_int(raw_v.get("jobs")),
            "input_bytes": _coerce_nonneg_int(raw_v.get("input_bytes")),
            "output_bytes": _coerce_nonneg_int(raw_v.get("output_bytes")),
        }
    if len(cleaned) > span:
        for old_key in sorted(cleaned)[:-span]:
            cleaned.pop(old_key, None)
    return cleaned


def _merge_day_totals(known: dict[str, Any], observed: dict[str, Any]) -> dict[str, int]:
    """Merge overlapping totals without double-counting retained detail records."""
    k_in, k_out = (_coerce_nonneg_int(known.get(key)) for key in ("input_bytes", "output_bytes"))
    d_in, d_out = (_coerce_nonneg_int(observed.get(key)) for key in ("input_bytes", "output_bytes"))
    k_jobs = _coerce_nonneg_int(known.get("jobs"))
    d_jobs = _coerce_nonneg_int(observed.get("jobs"))
    if (d_in or d_out) and (
        d_in > k_in or (d_in == k_in and (d_jobs > k_jobs or (not k_out and d_out > 0)))
    ):
        k_in, k_out = d_in, d_out
    return {"jobs": max(k_jobs, d_jobs), "input_bytes": k_in, "output_bytes": k_out}


def _backfill_daily_history(
    records: list[dict[str, Any]],
    legacy_daily: Any = None,
    *,
    now_ts: float | None = None,
) -> dict[str, dict[str, int]]:
    """Backfill compact per-day rollups from existing records and legacy `daily` totals."""
    observed: dict[date, dict[str, int]] = {}
    end = time.time() if now_ts is None else now_ts
    tz = get_display_tz()
    oldest = datetime.fromtimestamp(end, tz=tz).date() - timedelta(days=MAX_DAILY_HISTORY_DAYS - 1)
    # Skip only rows provably before the local-day window even across DST.
    utc_floor = datetime.combine(oldest, datetime.min.time(), tzinfo=UTC).timestamp() - 86400
    for rec in records:
        if not is_completed_history_record(rec):
            continue
        stamp = parse_history_timestamp(rec.get("timestamp"), tz=tz)
        if stamp is None or stamp > end or stamp < utc_floor:
            continue
        try:
            day = datetime.fromtimestamp(stamp, tz=tz).date()
        except (OSError, OverflowError, ValueError):
            continue
        if day < oldest:
            continue
        entry = observed.get(day)
        if entry is None:
            entry = {"jobs": 0, "input_bytes": 0, "output_bytes": 0}
            observed[day] = entry
        entry["jobs"] += 1
        size_in, size_out = _reported_sizes(rec)
        entry["input_bytes"] += size_in
        entry["output_bytes"] += size_out

    # Date keys avoid repeated ISO serialization for every retained row.
    # Preserve the persisted string-keyed format and legacy merging.
    rollup = {day.isoformat(): entry for day, entry in observed.items()}

    def _merge_legacy_day(key: str, raw_entry: dict[str, Any]) -> None:
        norm = _normalize_day_key(key)
        if not norm:
            return
        rollup[norm] = _merge_day_totals(rollup.get(norm) or {}, raw_entry)

    if isinstance(legacy_daily, dict):
        if "midnight" in legacy_daily:
            key = day_key_for_timestamp(legacy_daily.get("midnight"))
            if key:
                _merge_legacy_day(key, legacy_daily)
        else:
            for d_key, d_entry in legacy_daily.items():
                if isinstance(d_entry, dict):
                    _merge_legacy_day(str(d_key), d_entry)
    elif isinstance(legacy_daily, list):
        for d_entry in legacy_daily:
            if isinstance(d_entry, dict) and isinstance(d_entry.get("date"), str):
                _merge_legacy_day(d_entry["date"], d_entry)

    return prune_daily_history(rollup, now_ts=end)


def _reconcile_daily_history(existing, records, legacy_daily, *, now_ts=None):
    """Retain the most complete overlapping rollups before detail disappears."""
    observed = _backfill_daily_history(records, legacy_daily, now_ts=now_ts)
    merged = dict(existing)
    for key, entry in observed.items():
        merged[key] = _merge_day_totals(merged.get(key) or {}, entry)
    return prune_daily_history(merged, now_ts=now_ts)


def _snapshot_history(hist: dict[str, Any]) -> dict[str, Any]:
    """Build a thread/async-safe structural copy without deep-copying thousands of dicts."""
    snap = dict(hist)
    snap["records"] = list(hist.get("records") or ())
    if isinstance(hist.get("daily"), dict):
        snap["daily"] = dict(hist["daily"])
    if isinstance(hist.get("daily_history"), dict):
        snap["daily_history"] = {
            k: dict(v) for k, v in hist["daily_history"].items() if isinstance(v, dict)
        }
    if isinstance(hist.get("speed_ewma"), dict):
        snap["speed_ewma"] = dict(hist["speed_ewma"])
    if isinstance(hist.get("seen_unique_ids"), dict):
        snap["seen_unique_ids"] = dict(hist["seen_unique_ids"])
    if isinstance(hist.get("lifetime_records"), dict):
        snap["lifetime_records"] = dict(hist["lifetime_records"])
    return snap


def retained_history_records_snapshot() -> tuple[dict[str, Any], ...]:
    """Read the same retained history window without normalizing unrelated state."""
    with _history_thread_lock:
        hist = getattr(_bot, "encode_history", None)
        raw = hist.get("records") if isinstance(hist, dict) else None
        if not isinstance(raw, list):
            return ()
        limit = get_max_history_records()
        selected = []
        for row in reversed(raw):
            if isinstance(row, dict):
                selected.append(row)
                if len(selected) >= limit:
                    break
        # History rows are append-only records; the outer tuple is stable if
        # the ledger is pruned concurrently. Match the normalized tail order.
        return tuple(reversed(selected))


def history_hud_snapshot() -> tuple[tuple[dict[str, Any], ...], dict[str, Any] | None]:
    """Snapshot retained records and the current daily counters together."""
    with _history_thread_lock:
        hist = getattr(_bot, "encode_history", None)
        daily = hist.get("daily") if isinstance(hist, dict) else None
        return retained_history_records_snapshot(), dict(daily) if isinstance(daily, dict) else None


def history_records_for_dedup() -> tuple[dict[str, Any], ...]:
    """Preserve the retained history view used by duplicate checks."""
    return retained_history_records_snapshot()


def history_records_snapshot() -> list[Any]:
    """Copy only the append-only history rows for readers that need no rollups."""
    with _history_thread_lock:
        hist = getattr(_bot, "encode_history", None)
        records = hist.get("records") if isinstance(hist, dict) else None
        return list(records) if isinstance(records, (list, tuple)) else []


def dashboard_history_snapshot() -> dict[str, Any]:
    """Read a coherent metrics snapshot without copying unrelated history caches."""
    with _history_thread_lock:
        hist = getattr(_bot, "encode_history", None)
        if not isinstance(hist, dict):
            return {"records": []}
        snap = {
            key: hist[key] for key in ("total_jobs", "total_input_bytes", "total_output_bytes")
            if key in hist
        }
        records = hist.get("records")
        snap["records"] = list(records) if isinstance(records, (list, tuple)) else []
        for key in ("daily", "daily_history"):
            value = hist.get(key)
            if isinstance(value, dict):
                snap[key] = {k: dict(v) if isinstance(v, dict) else v for k, v in value.items()}
            elif key == "daily" and isinstance(value, list):
                snap[key] = [dict(v) if isinstance(v, dict) else v for v in value]
        if isinstance(hist.get("lifetime_records"), dict):
            snap["lifetime_records"] = dict(hist["lifetime_records"])
        return snap


def res_bucket_for_height(height: Any) -> str:
    """Map video pixel height into coarse resolution buckets for per-codec EWMA ETA."""
    try:
        h = int(height or 0)
    except (ValueError, TypeError, OverflowError):
        return "any"
    if h <= 0:
        return "any"
    if h <= 540:
        return "480p"
    if h <= 820:
        return "720p"
    if h <= 1200:
        return "1080p"
    return "4k"


def make_speed_ewma_key(preset: str = "", codec: str = "", height: Any = None) -> str:
    label = str(preset or codec or "default").strip().lower() or "default"
    return f"{label}:{res_bucket_for_height(height)}"


def _get_history_lock() -> asyncio.Lock:
    global _history_lock
    cur_loop = asyncio.get_running_loop()
    if _history_lock is None or _history_lock[0] is not cur_loop:
        lock = asyncio.Lock()
        _history_lock = (cur_loop, lock)
        return lock
    return _history_lock[1]


def _coerce_nonneg_int(val: Any) -> int:
    if type(val) is int:
        return max(0, val)
    try:
        return max(0, int(val or 0))
    except (ValueError, TypeError, OverflowError):
        return 0


def _parse_finite_float(val: Any) -> float | None:
    if val is None:
        return None
    try:
        value = float(val)
    except (ValueError, TypeError, OverflowError):
        return None
    return value if math.isfinite(value) else None


def _coerce_nonneg_float(val: Any) -> float:
    return max(0.0, _parse_finite_float(val) or 0.0)


def _empty_lifetime_records() -> dict[str, Any]:
    return {
        "lifetime_jobs": 0,
        "lifetime_in_bytes": 0,
        "lifetime_out_bytes": 0,
        "lifetime_saved_bytes": 0,
        "best_savings_pct": None,
        "best_savings_bytes": None,
        "fastest_fps": None,
        "largest_input_bytes": None,
    }


def _update_lifetime_records_for_job(
    lr: dict[str, Any],
    *,
    name: str,
    in_b: int,
    out_b: int,
    saved_pct: float,
    media_s: float,
    enc_s: float,
    avg_fps: float,
    remuxed: bool,
    ts: float,
) -> None:
    lr["lifetime_jobs"] = _coerce_nonneg_int(lr.get("lifetime_jobs")) + 1
    lr["lifetime_in_bytes"] = _coerce_nonneg_int(lr.get("lifetime_in_bytes")) + in_b
    lr["lifetime_out_bytes"] = _coerce_nonneg_int(lr.get("lifetime_out_bytes")) + out_b
    saved_this = max(0, in_b - out_b)
    lr["lifetime_saved_bytes"] = _coerce_nonneg_int(lr.get("lifetime_saved_bytes")) + saved_this
    short_name = str(name or "output")[:120]

    if in_b > 0:
        cur_pct = lr.get("best_savings_pct")
        cur_pct_value = _parse_finite_float(cur_pct.get("value")) if isinstance(cur_pct, dict) else None
        if cur_pct_value is None or saved_pct > cur_pct_value:
            lr["best_savings_pct"] = {
                "value": round(saved_pct, 2),
                "name": short_name,
                "in_bytes": in_b,
                "out_bytes": out_b,
                "ts": ts,
            }

        cur_largest = lr.get("largest_input_bytes")
        if not isinstance(cur_largest, dict) or in_b > _coerce_nonneg_int(cur_largest.get("value")):
            lr["largest_input_bytes"] = {
                "value": in_b,
                "name": short_name,
                "out_bytes": out_b,
                "ts": ts,
            }

    if saved_this > 0:
        cur_sb = lr.get("best_savings_bytes")
        if not isinstance(cur_sb, dict) or saved_this > _coerce_nonneg_int(cur_sb.get("value")):
            lr["best_savings_bytes"] = {
                "value": saved_this,
                "name": short_name,
                "pct": round(saved_pct, 2),
                "ts": ts,
            }

    fps_val = _coerce_nonneg_float(avg_fps)
    if fps_val > 0.0 and not remuxed:
        cur_fps = lr.get("fastest_fps")
        if not isinstance(cur_fps, dict) or fps_val > _coerce_nonneg_float(cur_fps.get("value")):
            lr["fastest_fps"] = {
                "value": round(fps_val, 2),
                "name": short_name,
                "speed_x": round(media_s / enc_s, 2) if (media_s > 0.0 and enc_s > 0.0) else 0.0,
                "ts": ts,
            }


def _normalize_speed_ewma(raw: Any) -> dict[str, float]:
    """Restore finite timing samples in the established oldest-first order."""
    if not isinstance(raw, dict):
        return {}
    # Serialized stores have unique string keys. For an oversized restore,
    # only parse enough newest valid values to fill the bounded ledger.
    # Mixed legacy keys can collide on str(key), so preserve their forward
    # update/eviction semantics rather than applying this shortcut.
    if len(raw) > MAX_SPEED_EWMA_KEYS and all(type(k) is str for k in raw):
        newest = {}
        for k, value in reversed(raw.items()):
            fv = _reported_float(value)
            if fv is not None and fv > 0:
                newest[k] = fv
                if len(newest) >= MAX_SPEED_EWMA_KEYS:
                    break
        return dict(reversed(newest.items()))
    cleaned = {}
    for k, value in raw.items():
        try:
            fv = float(value)
            if math.isfinite(fv) and fv > 0 and not isinstance(value, bool):
                cleaned[str(k)] = fv
                if len(cleaned) > MAX_SPEED_EWMA_KEYS:
                    cleaned.pop(next(iter(cleaned)))
        except (ValueError, TypeError, OverflowError):
            continue
    return cleaned


def ensure_history_dict(*, now_ts: float | None = None) -> dict[str, Any]:
    with _history_thread_lock:
        hist = getattr(_bot, "encode_history", None)
        if not isinstance(hist, dict):
            hist = {}
            _bot.encode_history = hist
        hist["total_jobs"] = _coerce_nonneg_int(hist.get("total_jobs"))
        hist["total_input_bytes"] = _coerce_nonneg_int(hist.get("total_input_bytes"))
        hist["total_output_bytes"] = _coerce_nonneg_int(hist.get("total_output_bytes"))
        hist["total_elapsed_s"] = _coerce_nonneg_float(hist.get("total_elapsed_s"))
        raw_records = hist.get("records")
        cleaned_recs = (
            [r for r in raw_records if isinstance(r, dict)]
            if isinstance(raw_records, list)
            else []
        )
        # Build missing legacy aggregates before older detail rows are discarded.
        max_recs = get_max_history_records()
        hist["records"] = cleaned_recs[-max_recs:] if len(cleaned_recs) > max_recs else cleaned_recs
        raw_dh = hist.get("daily_history")
        legacy_daily = hist.get("daily")
        dated_legacy = isinstance(legacy_daily, list) or (
            isinstance(legacy_daily, dict) and "midnight" not in legacy_daily
        )
        if isinstance(raw_dh, dict) and (
            raw_dh or (not hist["records"] and not isinstance(legacy_daily, (dict, list)))
        ):
            hist["daily_history"] = prune_daily_history(raw_dh, now_ts=now_ts)
            if len(cleaned_recs) > max_recs or (dated_legacy and legacy_daily):
                hist["daily_history"] = _reconcile_daily_history(
                    hist["daily_history"], cleaned_recs, legacy_daily, now_ts=now_ts
                )
        else:
            hist["daily_history"] = _backfill_daily_history(
                cleaned_recs, legacy_daily, now_ts=now_ts
            )
        raw_ewma = hist.get("speed_ewma")
        hist["speed_ewma"] = _normalize_speed_ewma(raw_ewma)
        raw_uids = hist.get("seen_unique_ids")
        if isinstance(raw_uids, dict):
            if len(raw_uids) <= MAX_SEEN_UNIQUE_IDS:
                hist["seen_unique_ids"] = {
                    str(k): v for k, v in raw_uids.items() if k and isinstance(v, dict)
                }
            else:
                # Restored snapshots can exceed the runtime cap. Walk newest
                # first, filtering malformed rows before counting them, then
                # restore oldest-first order for the normal eviction policy.
                newest = {}
                for k, v in reversed(raw_uids.items()):
                    if k and isinstance(v, dict):
                        newest.setdefault(str(k), v)
                        if len(newest) >= MAX_SEEN_UNIQUE_IDS:
                            break
                hist["seen_unique_ids"] = dict(reversed(newest.items()))
        else:
            hist["seen_unique_ids"] = {}

        raw_lr = hist.get("lifetime_records")
        lr = _empty_lifetime_records()
        if isinstance(raw_lr, dict):
            for k in ("lifetime_jobs", "lifetime_in_bytes", "lifetime_out_bytes", "lifetime_saved_bytes"):
                lr[k] = _coerce_nonneg_int(raw_lr.get(k))
            for k in ("best_savings_pct", "best_savings_bytes", "fastest_fps", "largest_input_bytes"):
                if isinstance(raw_lr.get(k), dict):
                    lr[k] = dict(raw_lr[k])
        elif hist["total_jobs"] > 0 or cleaned_recs:
            # One-time backfill from existing history aggregates + records
            lr["lifetime_jobs"] = hist["total_jobs"]
            lr["lifetime_in_bytes"] = hist["total_input_bytes"]
            lr["lifetime_out_bytes"] = hist["total_output_bytes"]
            lr["lifetime_saved_bytes"] = max(0, hist["total_input_bytes"] - hist["total_output_bytes"])
            best_pct_raw = None
            for rec in cleaned_recs:
                if not is_completed_history_record(rec):
                    continue
                r_in, r_out = _reported_sizes(rec)
                # Missing/invalid output is not a 100% compression success.
                r_pct = ((r_in - r_out) / r_in) * 100.0 if r_in > 0 and r_out > 0 else None
                r_saved = max(0, r_in - r_out) if r_pct is not None else 0
                best_pct = r_pct is not None and (best_pct_raw is None or r_pct > best_pct_raw)
                largest = r_in > 0 and (
                    not lr["largest_input_bytes"] or r_in > _coerce_nonneg_int(lr["largest_input_bytes"].get("value"))
                )
                best_bytes = r_saved > 0 and (
                    not lr["best_savings_bytes"] or r_saved > _coerce_nonneg_int(lr["best_savings_bytes"].get("value"))
                )
                if not (best_pct or largest or best_bytes):
                    continue
                r_ts = parse_history_timestamp(rec.get("timestamp")) or 0.0
                r_name = str(rec.get("name") or "output")[:120]
                if best_pct:
                    best_pct_raw = r_pct
                    lr["best_savings_pct"] = {"value": round(r_pct, 2), "name": r_name, "in_bytes": r_in, "out_bytes": r_out, "ts": r_ts}
                if largest:
                    lr["largest_input_bytes"] = {"value": r_in, "name": r_name, "out_bytes": r_out, "ts": r_ts}
                if best_bytes:
                    lr["best_savings_bytes"] = {"value": r_saved, "name": r_name, "pct": round(r_pct, 2), "ts": r_ts}
        hist["lifetime_records"] = lr
        return hist


def _record_completed_media_timeline(job_id: str, row: dict[str, Any]) -> None:
    """Link a confirmed delivery to the exact persisted History row."""
    from bot.utils import job_timeline

    if not job_timeline.is_enabled():
        return
    from bot.web.media import history_id

    hid = str(row.get("history_id") or "").strip() or history_id(row)
    # Storyboard fallback strips are generated on their first dashboard read.
    # Pre-rendering placeholders here wastes CPU and evicts useful cache entries.
    job_timeline.record_event(
        job_id,
        "delivered",
        meta={
            key: row.get(key)
            for key in ("name", "preset", "input_bytes", "output_bytes", "saved_pct", "codec", "height")
        } | {"history_id": hid},
        persist=True,
    )


async def _persist_history_change(snapshot, prev_hist, *, clearing: bool) -> bool:
    """Settle the admitted write and its rollback under the caller's history lock.

    The caller shields this entire operation, not just the database worker.
    Cancellation must not let another history mutation observe a state whose
    save has not yet succeeded or whose failed save still needs rolling back.
    """
    try:
        try:
            saved = await save2db2(snapshot, "history", _pre_snapshotted=True)
        except TypeError:
            saved = await save2db2(snapshot, "history")
        if saved is not False:
            return True
        with _history_thread_lock:
            _bot.encode_history = prev_hist
        if clearing:
            LOGS.error("[history_utils] Database refused clearing encode history; rolled back.")
        else:
            LOGS.error("[history_utils] Database refused encode history save; rolled back in-memory state.")
    except Exception as exc:
        with _history_thread_lock:
            _bot.encode_history = prev_hist
        if clearing:
            LOGS.warning("[history_utils] Failed to persist cleared encode history (rolled back): %s", exc)
        else:
            LOGS.warning("[history_utils] Failed to persist encode history (rolled back): %s", exc)
    return False


def telegram_delivered_output_uid(result: Any) -> str:
    """Return the exact ID of a successfully delivered, unsplit Telegram file."""
    part_count = getattr(result, "part_count", None)
    if getattr(result, "success", False) is not True or type(part_count) is not int or part_count != 1:
        return ""
    if getattr(result, "destination", "telegram") != "telegram":
        return ""
    message = getattr(result, "message", None)
    for field in ("video", "document"):
        value = getattr(getattr(message, field, None), "file_unique_id", None)
        if isinstance(value, str) and 0 < len(value.strip()) <= 256:
            return value.strip()
    # A confirmed durable delivery may resume without a live Message object.
    # Only the exact stored ID, never the chat-local message ID, is a match.
    value = getattr(result, "output_file_unique_id", None)
    if getattr(result, "destination", None) == "telegram" and isinstance(value, str) and 0 < len(value.strip()) <= 256:
        return value.strip()
    return ""


async def record_encode_history(
    *,
    name: str,
    input_bytes: int,
    output_bytes: int,
    elapsed_s: float,
    codec: str = "",
    preset: str = "",
    remuxed: bool = False,
    fallback: bool = False,
    media_seconds: float = 0.0,
    dl_seconds: float = 0.0,
    up_seconds: float = 0.0,
    height: int = 0,
    file_unique_id: str = "",
    output_file_unique_id: str = "",
    avg_fps: float = 0.0,
    delivery_receipt: dict | None = None,
    lineage: dict | None = None,
    timeline_job_id: str | None = None,
) -> None:
    """Append a completed encode record to the cumulative ledger and persist."""
    in_b = max(0, int(input_bytes or 0))
    out_b = max(0, int(output_bytes or 0))
    dur_s = max(0.0, float(elapsed_s or 0.0))
    m_s = max(0.0, float(media_seconds or 0.0))
    dl_s = max(0.0, float(dl_seconds or 0.0))
    up_s = max(0.0, float(up_seconds or 0.0))
    h_px = _coerce_nonneg_int(height)
    uid_str = str(file_unique_id or "").strip()
    output_uid = output_file_unique_id.strip() if isinstance(output_file_unique_id, str) else ""
    if len(output_uid) > 256:
        output_uid = ""
    saved_pct = ((in_b - out_b) / in_b) * 100.0 if in_b > 0 else 0.0

    async with _get_history_lock():
        with _history_thread_lock:
            now_ts = time.time()
            hist = ensure_history_dict(now_ts=now_ts)
            prev_hist = _snapshot_history(hist)
            hist["total_jobs"] = _coerce_nonneg_int(hist.get("total_jobs")) + 1
            hist["total_input_bytes"] = _coerce_nonneg_int(hist.get("total_input_bytes")) + in_b
            hist["total_output_bytes"] = _coerce_nonneg_int(hist.get("total_output_bytes")) + out_b
            hist["total_elapsed_s"] = _coerce_nonneg_float(hist.get("total_elapsed_s")) + dur_s

            # The stored rollups can be incomplete after a legacy restore.
            # Reconcile the retained detail once on append, before evicting a row.
            hist["daily_history"] = _reconcile_daily_history(
                hist["daily_history"], hist["records"], hist.get("daily"), now_ts=now_ts
            )
            day_key = day_key_for_timestamp(now_ts)
            day_entry: dict[str, int] | None = None
            if day_key:
                daily_hist = hist["daily_history"]
                prev_day = daily_hist.get(day_key) or {}
                day_entry = {
                    "jobs": _coerce_nonneg_int(prev_day.get("jobs")) + 1,
                    "input_bytes": _coerce_nonneg_int(prev_day.get("input_bytes")) + in_b,
                    "output_bytes": _coerce_nonneg_int(prev_day.get("output_bytes")) + out_b,
                }
                daily_hist[day_key] = day_entry
                hist["daily_history"] = prune_daily_history(daily_hist, now_ts=now_ts)

            from bot.utils.queue_intel import daily_totals

            # The canonical day entry already includes all retained and legacy
            # totals plus this job. Use it for the compatibility mirror too.
            daily = daily_totals(hist["records"] if day_entry is None else (), hist.get("daily"), now_ts)
            if day_entry is not None:
                daily.update(day_entry)
            else:
                daily["input_bytes"] = _coerce_nonneg_int(daily.get("input_bytes")) + in_b
                daily["output_bytes"] = _coerce_nonneg_int(daily.get("output_bytes")) + out_b
                daily["jobs"] = _coerce_nonneg_int(daily.get("jobs")) + 1
            hist["daily"] = daily
            hist["records"].append(
                {
                    **(lineage or {}),
                    # Keep the exact source identity alongside retained detail.
                    # The separate bounded receipt ledger can evict it first.
                    **({"file_unique_id": uid_str} if _exact_history_uid(uid_str) else {}),
                    **({"output_file_unique_id": output_uid} if output_uid else {}),
                    "name": str(name or "output"),
                    "input_bytes": in_b,
                    "output_bytes": out_b,
                    "saved_pct": round(saved_pct, 2),
                    "encode_seconds": round(dur_s, 2),
                    "media_seconds": round(m_s, 2),
                    "dl_seconds": round(dl_s, 2),
                    "up_seconds": round(up_s, 2),
                    "codec": str(codec or ""),
                    "preset": str(preset or ""),
                    "height": h_px,
                    "remuxed": bool(remuxed),
                    "fallback": bool(fallback),
                    "timestamp": now_ts,
                }
            )
            max_records = get_max_history_records()
            if len(hist["records"]) > max_records:
                hist["records"] = hist["records"][-max_records:]

            _update_lifetime_records_for_job(
                hist["lifetime_records"],
                name=name,
                in_b=in_b,
                out_b=out_b,
                saved_pct=saved_pct,
                media_s=m_s,
                enc_s=dur_s,
                avg_fps=avg_fps,
                remuxed=bool(remuxed),
                ts=now_ts,
            )

            from bot.utils.smart_ops import check_speed, outcome, speed

            outcome(False)
            if getattr(_bot, "anomaly_alerts_enabled", False):
                check_speed(speed(hist["records"][-1]), hist["records"][:-1])

            # Update per-codec/preset/resolution EWMA real-time-factor (encode_s / media_s)
            if m_s > 5.0 and dur_s > 0.5 and not remuxed and str(codec).lower() not in ("copy", "remux"):
                sample_rtf = max(0.01, min(50.0, dur_s / m_s))
                ewma = hist["speed_ewma"]
                label = str(preset or codec or "default").strip().lower() or "default"
                bucket = res_bucket_for_height(h_px)
                keys_to_update = [f"{label}:{bucket}"]
                if bucket != "any":
                    keys_to_update.append(f"{label}:any")
                if not preset and label != "default":
                    keys_to_update.append(f"default:{bucket}")
                    if bucket != "any":
                        keys_to_update.append("default:any")
                family = _speed_codec(codec)
                if family:
                    keys_to_update.extend((f"{family}:{bucket}", f"{family}:any"))
                    if in_b:
                        for band in {bucket, "any"}:
                            rate_key = f"mbs/{family}:{band}"
                            mbps = in_b / (1 << 20) / dur_s
                            previous = ewma.pop(rate_key, mbps)
                            ewma[rate_key] = _SPEED_EWMA_ALPHA * mbps + (1 - _SPEED_EWMA_ALPHA) * previous
                for ek in dict.fromkeys(keys_to_update):
                    prev_v = ewma.get(ek)
                    if isinstance(prev_v, (int, float)) and prev_v > 0.0:
                        new_v = (_SPEED_EWMA_ALPHA * sample_rtf) + ((1.0 - _SPEED_EWMA_ALPHA) * float(prev_v))
                    else:
                        new_v = sample_rtf
                    # Refresh recency order
                    ewma.pop(ek, None)
                    ewma[ek] = round(new_v, 4)
                while len(ewma) > MAX_SPEED_EWMA_KEYS:
                    oldest_k = next(iter(ewma))
                    ewma.pop(oldest_k, None)

            # Record Telegram file_unique_id in bounded 5,000-entry O(1) dedup ledger
            if uid_str:
                seen_map = hist["seen_unique_ids"]
                previous = seen_map.pop(uid_str, {})
                raw_variants = previous.get("variants")
                variants = dict(raw_variants) if isinstance(raw_variants, dict) else {}
                if delivery_receipt and delivery_receipt.get("recipe_fp") and not delivery_receipt.get("is_split"):
                    fp = delivery_receipt["recipe_fp"]
                    variants.pop(fp, None)
                    rec_copy = dict(delivery_receipt)
                    if isinstance(rec_copy.get("caption"), str) and len(rec_copy["caption"]) > 256:
                        rec_copy["caption"] = rec_copy["caption"][:256]
                    variants[fp] = rec_copy
                    if len(variants) > 4:
                        variants.pop(next(iter(variants)))
                seen_map[uid_str] = {
                    "name": str(name or "output"),
                    "ts": now_ts,
                    "size": in_b,
                }
                if variants:
                    seen_map[uid_str]["variants"] = variants
                while len(seen_map) > MAX_SEEN_UNIQUE_IDS:
                    oldest_uid = next(iter(seen_map))
                    seen_map.pop(oldest_uid, None)

            snapshot = _snapshot_history(hist)
        if not await await_worker_completion(_persist_history_change(snapshot, prev_hist, clearing=False)):
            return

    # Reports are optional and must not block the history lock or mark a job
    # delivered while encoding/uploading is still in progress.
    if timeline_job_id and snapshot["records"]:
        try:
            await asyncio.to_thread(_record_completed_media_timeline, timeline_job_id, snapshot["records"][-1])
        except Exception as exc:  # noqa: BLE001
            LOGS.debug("[history_utils] Optional completed media timeline skipped: %s", exc)


def _get_history_mapping_fast(field: str) -> dict[str, Any]:
    """O(1) read accessor for nested history dicts without rebuilding all 5,000+ entries."""
    hist = getattr(_bot, "encode_history", None)
    if isinstance(hist, dict):
        sub = hist.get(field)
        if isinstance(sub, dict):
            return sub
    # Legacy missing or malformed maps contain no usable lookup entries.
    # Leave normalization to write paths; an ETA or dedup read must not
    # mutate or trim retained history as a side effect.
    return {}


def lookup_seen_unique_id(file_unique_id: str) -> dict[str, Any] | None:
    """Find a prior input UID or an exact retained delivered output UID."""
    uid = str(file_unique_id or "").strip()
    if not uid:
        return None
    seen = _get_history_mapping_fast("seen_unique_ids")
    entry = seen.get(uid)
    if isinstance(entry, dict):
        return dict(entry)
    # The bounded receipt ledger may be shorter than the retained details.
    # A history-only match detects a duplicate, never a reusable receipt.
    for row in reversed(retained_history_records_snapshot()):
        if not is_completed_history_record(row):
            continue
        if _exact_history_uid(row.get("file_unique_id")) == uid:
            size_key = "input_bytes"
        elif _exact_history_uid(row.get("output_file_unique_id")) == uid:
            size_key = "output_bytes"
        else:
            continue
        return {
            "name": row.get("name") or "output",
            "ts": row.get("timestamp", 0.0),
            "size": row.get(size_key, 0),
        }
    return None


_SPEED_CODEC_ALIASES = {
    "libx265": "hevc", "h265": "hevc", "libx264": "h264", "avc": "h264",
    "libsvtav1": "av1", "libaom-av1": "av1",
}


def _speed_codec(codec):
    value = str(codec or "").lower().strip()
    return _SPEED_CODEC_ALIASES.get(value, value)


def _matching_speed_values(ewma, bucket, labels):
    """Yield positive finite samples in label and resolution priority order."""
    for label in labels:
        if not label:
            continue
        keys = (f"{label}:{bucket}", f"{label}:any") if bucket != "any" else (f"{label}:any",)
        for key in keys:
            raw = ewma.get(key)
            if raw is None or isinstance(raw, bool):
                continue
            value = _parse_finite_float(raw)
            if value is not None and value > 0.0:
                yield value


def _bucket_prediction(seconds, size, codec, height, *, preset=None):
    """Return a measured encode cost and whether it is size-based."""
    ewma = _get_history_mapping_fast("speed_ewma")
    if not ewma:
        return None
    duration = _reported_float(seconds) or 0.0
    byte_count = _reported_float(size) or 0.0
    bucket = res_bucket_for_height(height)
    raw_codec = str(codec or "").lower().strip()
    family = _SPEED_CODEC_ALIASES.get(raw_codec, raw_codec)
    preset_label = str(preset or "").lower().strip()
    if duration > 0.0:
        # Specific preset measurements are more representative than a codec-
        # wide average. Retain legacy codec keys as a fallback. Try duration
        # samples across all bands before guessing from file size.
        labels = (preset_label, family, raw_codec if raw_codec != family else "")
        for rtf in _matching_speed_values(ewma, bucket, labels):
            predicted = duration * rtf
            if math.isfinite(predicted) and predicted > 0:
                return predicted, False
    if byte_count > 0.0 and family:
        for rate in _matching_speed_values(ewma, bucket, (f"mbs/{family}",)):
            predicted = byte_count / (1 << 20) / rate
            if math.isfinite(predicted) and predicted > 0:
                return predicted, True
    return None


def bucket_seconds(seconds, size, codec, height, *, preset=None):
    """Lookup matching preset/codec timing without scanning the ledger."""
    prediction = _bucket_prediction(seconds, size, codec, height, preset=preset)
    return prediction[0] if prediction is not None else None


def lookup_speed_ewma_rtf(
    *,
    preset: str | None = None,
    codec: str | None = None,
    height: Any = None,
) -> float | None:
    """Look up the best matching EWMA real-time-factor (encode_s / media_s) in O(1)."""
    ewma = _get_history_mapping_fast("speed_ewma")
    if not ewma:
        return None
    bucket = res_bucket_for_height(height)
    p_lbl = str(preset or "").strip().lower()
    c_lbl = str(codec or "").strip().lower()
    return next(_matching_speed_values(ewma, bucket, (p_lbl, c_lbl, "default")), None)


def _hbs0(val: Any) -> str:
    """Human-readable byte formatter that never returns empty string for 0."""
    return hbs(_coerce_nonneg_int(val)) or "0 B"


def format_storage_change_html(input_bytes: int, output_bytes: int, *, savings_label: str) -> str:
    """Show net savings or growth with consistent byte and percentage signs."""
    change = input_bytes - output_bytes if input_bytes > 0 else 0
    pct = (abs(change) / input_bytes) * 100.0 if input_bytes > 0 else 0.0
    label = "Storage Growth" if change < 0 else savings_label
    return f"• <b>{html_escape(label)}:</b> <code>{html_escape(_hbs0(abs(change)))}</code> (<code>{pct:.1f}%</code>)"


def compute_speed_averages() -> tuple[float | None, float, float | None]:
    """Read only the recent valid rows and aggregate counters needed for ETA."""
    # Normalization prunes and rebuilds daily, UID and lifetime mappings.
    # A read-only estimate needs at most 30 completed samples, not that work
    # or those mutations. Skip unfinished attempts without crossing the same
    # retained-record boundary as normalization.
    with _history_thread_lock:
        hist = getattr(_bot, "encode_history", None)
        hist = hist if isinstance(hist, dict) else {}
        raw_records = hist.get("records")
        records = []
        if isinstance(raw_records, list):
            retained_limit = get_max_history_records()
            retained = 0
            for rec in reversed(raw_records):
                if not isinstance(rec, dict):
                    continue
                retained += 1
                if is_completed_history_record(rec):
                    # Keep only the ETA fields, not an entire media ledger row.
                    records.append((
                        rec.get("encode_seconds"), rec.get("media_seconds"),
                        rec.get("dl_seconds"), rec.get("up_seconds"),
                        bool(rec.get("remuxed")),
                    ))
                if retained >= retained_limit or len(records) >= 30:
                    break
        raw_jobs = hist.get("total_jobs")
        total_jobs = 0 if isinstance(raw_jobs, bool) else _coerce_nonneg_int(raw_jobs)
        total_elapsed = max(0.0, _reported_float(hist.get("total_elapsed_s")) or 0.0)

    rtf_samples: list[float] = []
    overhead_samples: list[float] = []
    for enc, med, dl, up, remuxed in reversed(records):
        enc_s = max(0.0, _reported_float(enc) or 0.0)
        med_s = max(0.0, _reported_float(med) or 0.0)
        dl_s = max(0.0, _reported_float(dl) or 0.0)
        up_s = max(0.0, _reported_float(up) or 0.0)
        if med_s > 5.0 and enc_s > 0.5 and not remuxed:
            rtf_samples.append(enc_s / med_s)
        overhead = dl_s + up_s
        if overhead > 0 and math.isfinite(overhead):
            overhead_samples.append(overhead)

    avg_rtf = (sum(rtf_samples) / len(rtf_samples)) if rtf_samples else None
    if avg_rtf is not None and not math.isfinite(avg_rtf):
        avg_rtf = None
    avg_overhead = (sum(overhead_samples) / len(overhead_samples)) if overhead_samples else 30.0
    if not math.isfinite(avg_overhead):
        avg_overhead = 30.0
    avg_job = (total_elapsed / total_jobs) if (total_jobs > 0 and total_elapsed > 0) else None
    return avg_rtf, avg_overhead, avg_job


def estimate_job_seconds(
    media_seconds: float | str | None = None,
    *,
    preset: str | None = None,
    codec: str | None = None,
    height: Any = None,
    size_bytes=None,
    _precomputed: tuple[float | None, float, float | None] | None = None,
) -> tuple[float, bool]:
    """Estimate total processing time (encode + dl/up overhead) for a queued job.

    Prefers per-codec/preset/resolution EWMA speed when available, falling back to global averages.
    Returns `(estimated_seconds, is_approx)`.
    """
    avg_rtf, avg_overhead, avg_job = (
        _precomputed if _precomputed is not None else compute_speed_averages()
    )
    duration = 0.0 if isinstance(media_seconds, bool) else _coerce_nonneg_float(media_seconds)
    measured = _bucket_prediction(duration, size_bytes, codec, height, preset=preset)
    if measured is not None:
        predicted, approximate = measured
        estimate = predicted + avg_overhead
        if math.isfinite(estimate):
            return max(10.0, estimate), approximate
    if duration > 0.0:
        # Even finite observations can overflow when multiplied or added.
        # Try the next default bucket before falling back to global timings.
        ewma = _get_history_mapping_fast("speed_ewma")
        if ewma:
            for rtf in _matching_speed_values(ewma, res_bucket_for_height(height), ("default",)):
                estimate = duration * rtf + avg_overhead
                if math.isfinite(estimate):
                    return max(10.0, estimate), False
        if avg_rtf is not None:
            estimate = duration * avg_rtf + avg_overhead
            if math.isfinite(estimate):
                return max(10.0, estimate), False
        estimate = duration * 0.85 + avg_overhead
        if math.isfinite(estimate):
            return max(15.0, estimate), True

    if avg_job is not None:
        estimate = avg_job + avg_overhead
        if math.isfinite(estimate):
            return max(15.0, estimate), True

    return 180.0, True


async def clear_encode_history() -> None:
    async with _get_history_lock():
        with _history_thread_lock:
            prev_hist = _snapshot_history(ensure_history_dict())
            _bot.encode_history = {
                "total_jobs": 0,
                "total_input_bytes": 0,
                "total_output_bytes": 0,
                "total_elapsed_s": 0.0,
                "records": [],
                "daily_history": {},
                "speed_ewma": {},
                "seen_unique_ids": {},
                "lifetime_records": _empty_lifetime_records(),
            }
            snapshot = _snapshot_history(_bot.encode_history)
        await await_worker_completion(_persist_history_change(snapshot, prev_hist, clearing=True))


def format_history_report(limit: int = 10) -> str:
    # This report needs four scalar totals and a small recent window, not
    # normalization of dedup receipts, lifetime records, or daily rollups.
    # Capture them coherently without modifying the ledger during a read.
    with _history_thread_lock:
        hist = getattr(_bot, "encode_history", None)
        hist = hist if isinstance(hist, dict) else {}
        total_jobs = _coerce_nonneg_int(hist.get("total_jobs"))
        total_in = _coerce_nonneg_int(hist.get("total_input_bytes"))
        total_out = _coerce_nonneg_int(hist.get("total_output_bytes"))
        total_elapsed = _coerce_nonneg_float(hist.get("total_elapsed_s"))
        raw_records = hist.get("records")
        record_count = 0
        recent = []
        cap = get_max_history_records()
        take = limit if isinstance(limit, int) and limit > 0 else cap
        if isinstance(raw_records, list):
            record_count = min(cap, sum(map(isinstance, raw_records, repeat(dict))))
            recent = list(islice(
                (record for record in reversed(raw_records) if isinstance(record, dict)),
                min(take, record_count),
            ))

    if total_jobs <= 0 and not record_count:
        return "<b>📊 Encode History</b>\n\n<i>No completed encodes recorded yet.</i>"

    avg_time = time_formatter(total_elapsed / max(1, total_jobs))

    lines = [
        "<b>📊 Encode Ledger &amp; Compression Stats</b>",
        f"• <b>Completed Jobs:</b> <code>{total_jobs}</code>",
        f"• <b>Total Processed:</b> <code>{html_escape(_hbs0(total_in))} → {html_escape(_hbs0(total_out))}</code>",
        format_storage_change_html(total_in, total_out, savings_label="Net Space Saved"),
        f"• <b>Avg Encode Time:</b> <code>{html_escape(avg_time)}</code>",
        "",
        f"<b>Recent Encodes (Last {min(limit, record_count)}):</b>",
    ]
    rec_lines: list[str] = []
    # Preserve legacy zero/negative slice semantics as well as normal limits.
    displayed = recent if limit == 0 else recent[:limit]
    for idx, rec in enumerate(displayed, start=1):
        nm = str(rec.get("name") or "file")
        disp = (nm[:42] + "…") if len(nm) > 42 else nm
        in_str = _hbs0(_coerce_nonneg_int(rec.get("input_bytes")))
        out_str = _hbs0(_coerce_nonneg_int(rec.get("output_bytes")))
        pct = _parse_finite_float(rec.get("saved_pct")) or 0.0
        dur = time_formatter(_coerce_nonneg_float(rec.get("encode_seconds")))
        badges = []
        if rec.get("category"):
            badges.append(str(rec["category"]))
        if rec.get("ssim") is not None:
            badges.append(f"SSIM {rec['ssim']}")
        if rec.get("bypass_reason"):
            badges.append(str(rec["bypass_reason"]))
        if rec.get("remuxed"):
            badges.append("⚡Remux")
        if rec.get("fallback"):
            badges.append("🔄SW")
        badge_txt = f" [{' '.join(badges)}]" if badges else ""
        rec_lines.append(
            f"{idx:>2}. {disp}{badge_txt}\n"
            f"    └ {in_str} → {out_str} ({pct:.1f}% saved, {dur})"
        )

    lines.append(expandable_quote("\n".join(rec_lines)))
    lines.append("\n<i>(Use <code>/history stats [7d|30d|all]</code> for analytics or <code>/history clear</code> to reset.)</i>")
    return "\n".join(lines)


# ======================================================================
# E-22: Rich Compression Analytics & Pillow Dark-Theme Chart
# ======================================================================

_WINDOW_SECONDS = {
    "7d": 7 * 86400.0,
    "30d": 30 * 86400.0,
    "all": None,
}


def normalize_stats_window(window: str | None) -> str:
    low = str(window or "all").strip().lower()
    if low in ("7", "7d", "week", "w"):
        return "7d"
    if low in ("30", "30d", "month", "m"):
        return "30d"
    return "all"


def _reported_sizes(record: dict[str, Any]) -> tuple[int, int]:
    """For read-only reports, treat legacy boolean size flags as unknown."""
    source, output = record.get("input_bytes"), record.get("output_bytes")
    return (
        0 if isinstance(source, bool) else _coerce_nonneg_int(source),
        0 if isinstance(output, bool) else _coerce_nonneg_int(output),
    )


def _reported_float(value: Any) -> float | None:
    return None if isinstance(value, bool) else _parse_finite_float(value)


def is_completed_history_record(record: Any) -> bool:
    """Use only successful, finished job records for completed-job estimates."""
    return (
        isinstance(record, dict)
        and record.get("status", "completed") in ("completed", "success")
        and record.get("success") is not False
        and not record.get("quarantined")
    )


def _exact_history_uid(uid: Any) -> str:
    if isinstance(uid, str) and 0 < len(uid) <= 256 and uid == uid.strip():
        return uid
    return ""


def completed_history_input_uid(record: Any) -> str:
    """Return a retained exact input UID, without inventing a receipt."""
    if not is_completed_history_record(record):
        return ""
    return _exact_history_uid(record.get("file_unique_id"))


def completed_telegram_output_uid(record: Any) -> str:
    """Return only an exact, well-formed UID from a completed delivery record."""
    if not is_completed_history_record(record):
        return ""
    return _exact_history_uid(record.get("output_file_unique_id"))


def _encode_timing(record: dict[str, Any]) -> tuple[float, float] | None:
    if record.get("remuxed"):
        return None
    media = _reported_float(record.get("media_seconds")) or 0.0
    elapsed = _reported_float(record.get("encode_seconds")) or 0.0
    return (media, elapsed) if media > 0.0 and elapsed > 0.0 else None


def average_encode_speed(records: Iterable[dict[str, Any]]) -> float:
    """Return media seconds per encode second from complete, non-remux samples."""
    media_total = elapsed_total = 0.0
    for record in records:
        timing = _encode_timing(record)
        if timing:
            media, elapsed = timing
            media_total += media
            elapsed_total += elapsed
    if not (math.isfinite(media_total) and math.isfinite(elapsed_total)) or not elapsed_total:
        return 0.0
    return _coerce_nonneg_float(media_total / elapsed_total)


def compute_history_analytics(
    window: str = "all",
    *,
    now_ts: float | None = None,
    include_ranking_records: bool = False,
) -> dict[str, Any]:
    """Aggregate compression, throughput, per-preset breakdown, and best/worst records."""
    win = normalize_stats_window(window)
    # This report only reads retained detail rows. Avoid normalizing or
    # copying unrelated lifetime, daily and receipt mappings.
    records = retained_history_records_snapshot()
    cutoff_delta = _WINDOW_SECONDS[win]
    ref_now = time.time() if now_ts is None else float(now_ts)

    filtered: list[dict[str, Any]] = []
    ranking_records = [] if include_ranking_records else None
    tz = get_display_tz() if cutoff_delta is not None else None
    for rec in records:
        if cutoff_delta is not None:
            ts = parse_history_timestamp(rec.get("timestamp"), tz=tz)
            if ts is None or not ref_now - cutoff_delta <= ts <= ref_now:
                continue
        # Preset efficiency includes the success rate, so its input also
        # needs unsuccessful attempts within this same time window.
        if ranking_records is not None:
            ranking_records.append(rec)
        # Match dashboard analytics and Wrapped: a failed/held/pending
        # ledger row is not a completed encode. Missing legacy status is
        # still accepted for older successful history records.
        if not is_completed_history_record(rec):
            continue
        filtered.append(rec)

    total_in = total_out = 0
    total_enc_s = sum(max(0.0, _reported_float(r.get("encode_seconds")) or 0.0) for r in filtered)
    measured_in = measured_out = measured_jobs = 0

    groups: dict[str, dict[str, Any]] = {}
    best_rec = None
    worst_rec = None
    for r in filtered:
        in_b, out_b = _reported_sizes(r)
        total_in += in_b
        total_out += out_b
        measured = in_b > 0 and out_b > 0
        if measured:
            measured_jobs += 1
            measured_in += in_b
            measured_out += out_b
        pct = ((in_b - out_b) / in_b) * 100.0 if measured else _reported_float(r.get("saved_pct"))
        if pct is not None and pct <= 100:
            if best_rec is None or pct > best_rec["saved_pct"]:
                best_rec = {"name": str(r.get("name") or "file"), "saved_pct": pct, "in_b": in_b, "out_b": out_b}
            if worst_rec is None or pct < worst_rec["saved_pct"]:
                worst_rec = {"name": str(r.get("name") or "file"), "saved_pct": pct, "in_b": in_b, "out_b": out_b}

        grp_key = str(r.get("preset") or r.get("codec") or ("remux" if r.get("remuxed") else "default")).strip() or "default"
        g = groups.setdefault(grp_key, {"label": grp_key, "count": 0, "in_bytes": 0, "out_bytes": 0, "measured_size_jobs": 0})
        g["count"] += 1
        if measured:
            g["in_bytes"] += in_b
            g["out_bytes"] += out_b
            g["measured_size_jobs"] += 1

    # Compare the exact percentages above; round only for display.
    for record in (best_rec, worst_rec):
        if record is not None:
            record["saved_pct"] = round(record["saved_pct"], 1)

    group_list = []
    for g in groups.values():
        g_in = g["in_bytes"]
        g_out = g["out_bytes"]
        g["saved_pct"] = round(((g_in - g_out) / g_in) * 100.0, 1) if g_in > 0 else None
        group_list.append(g)
    group_list.sort(key=lambda x: x["in_bytes"], reverse=True)

    result = {
        "window": win,
        "count": len(filtered),
        "records": filtered,
        "total_in": total_in,
        "total_out": total_out,
        "measured_input_bytes": measured_in,
        "measured_output_bytes": measured_out,
        "measured_size_jobs": measured_jobs,
        "saved_bytes": max(0, measured_in - measured_out),
        "saved_pct": round(100.0 * (measured_in - measured_out) / measured_in, 1) if measured_jobs else None,
        "avg_encode_s": (total_enc_s / len(filtered)) if filtered else 0.0,
        "avg_speed_x": round(average_encode_speed(filtered), 2),
        "best": best_rec,
        "worst": worst_rec,
        "groups": group_list,
    }
    if ranking_records is not None:
        result["ranking_records"] = ranking_records
    return result


def format_history_stats_report(window: str = "all", *, now_ts: float | None = None) -> tuple[str, list[list[Any]]]:
    """Build rich HTML analytics card + interactive timeframe/chart buttons."""
    from bot.utils.ui_utils import ui_button

    win = normalize_stats_window(window)
    st = compute_history_analytics(win, now_ts=now_ts, include_ranking_records=True)
    win_lbl = {"7d": "Last 7 Days", "30d": "Last 30 Days", "all": "All Recorded"}[win]

    tab_row = [
        ui_button(
            f"• {lbl} •" if k == win else lbl,
            data=f"hst_w_{k}",
            style="primary" if k == win else "default",
        )
        for k, lbl in (("7d", "7d"), ("30d", "30d"), ("all", "All"))
    ]
    tab_row.append(ui_button("🏆 Records", data="hst_rec", style="default"))
    buttons: list[list[Any]] = [tab_row]

    if st["count"] <= 0:
        html = (
            f"<b>📈 Encode Analytics ({win_lbl})</b>\n\n"
            f"<i>No completed encodes recorded in this timeframe.</i>"
        )
        return html, buttons

    speed_txt = f"{st['avg_speed_x']:.2f}x" if st["avg_speed_x"] > 0 else "N/A"
    lines = [
        f"<b>📈 Encode Analytics — {win_lbl}</b>",
        f"• <b>Jobs:</b> <code>{st['count']}</code> | <b>Avg Speed:</b> <code>{speed_txt}</code> | "
        f"<b>Avg Time:</b> <code>{html_escape(time_formatter(st['avg_encode_s']))}</code>",
    ]
    measured = st["measured_size_jobs"]
    if measured:
        label = "Volume" if measured == st["count"] else f"Measured volume ({measured}/{st['count']} jobs)"
        lines.append(f"• <b>{label}:</b> <code>{html_escape(_hbs0(st['measured_input_bytes']))} → {html_escape(_hbs0(st['measured_output_bytes']))}</code>")
        lines.append(format_storage_change_html(st["measured_input_bytes"], st["measured_output_bytes"], savings_label="Net Saved"))
    else:
        lines.append("• <b>Storage change:</b> unknown (no recorded input/output size pairs)")
    if st["best"]:
        b = st["best"]
        lines.append(
            f"• <b>🏆 Best Saving:</b> <code>{html_escape(b['name'][:34])}</code> "
            f"(<code>{b['saved_pct']:.1f}%</code>)"
        )
    if st["worst"] and st["count"] > 1:
        w = st["worst"]
        lines.append(
            f"• <b>📉 Smallest Saving:</b> <code>{html_escape(w['name'][:34])}</code> "
            f"(<code>{w['saved_pct']:.1f}%</code>)"
        )

    from bot.utils.analytics_utils import rank_presets
    leaders = rank_presets(st["ranking_records"])[:3]
    if leaders:
        lines.append("\n<b>Best presets by efficiency</b>")
        for row in leaders:
            quality = f" · SSIM {row['avg_ssim']:.3f}" if row["avg_ssim"] is not None else ""
            saved = (f"{row['avg_saved_pct']:.1f}% saved ({row['savings_samples']}/{row['completed']} samples)"
                     if row['avg_saved_pct'] is not None else "savings unknown")
            speed = (f"{row['avg_speed']:.2f}×" if row["speed_samples"] else "speed unknown")
            lines.append(f"{html_escape(row['name'][:24])} · {saved} · {speed}{quality}")

    if st["groups"]:
        grp_lines = []
        for g in st["groups"][:8]:
            coverage = g["measured_size_jobs"]
            volume = (f"{_hbs0(g['in_bytes'])} → {_hbs0(g['out_bytes'])} ({g['saved_pct']:.1f}%)"
                      if coverage else "size savings unknown")
            if coverage != g["count"]:
                volume += f" [{coverage}/{g['count']} size samples]"
            grp_lines.append(f"{g['label']:<12} | {g['count']:>3} jobs | {volume}")
        lines.append("")
        lines.append("<b>By Preset / Codec:</b>")
        lines.append(expandable_quote("\n".join(grp_lines)))

    buttons.append([ui_button("📊 Render Compression Chart", data=f"hst_chart_{win}", style="success")])
    return "\n".join(lines), buttons


def _fmt_record_date(ts: Any) -> str:
    tz = get_display_tz()
    value = parse_history_timestamp(ts, tz=tz)
    if value is None:
        return "-"
    try:
        return datetime.fromtimestamp(value, tz=tz).strftime("%Y-%m-%d")
    except (OSError, OverflowError, ValueError):
        return "-"


def _lifetime_report_snapshot() -> tuple[dict[str, Any], dict[str, Any], bool]:
    """Read only the lifetime cards and totals needed by the Records panel."""
    with _history_thread_lock:
        hist = getattr(_bot, "encode_history", None)
        # Preserve one-time legacy backfill, including records that may be
        # pruned. Once the cards exist, no unrelated normalization is needed.
        if not isinstance(hist, dict) or not isinstance(hist.get("lifetime_records"), dict):
            hist = ensure_history_dict()
        raw = hist["lifetime_records"]
        lifetime = {
            key: dict(value) if isinstance(value, dict) else value
            for key in _empty_lifetime_records()
            if (value := raw.get(key)) is not None
        }
        totals = {
            key: hist.get(key)
            for key in ("total_jobs", "total_input_bytes", "total_output_bytes")
        }
        records = hist.get("records")
        has_records = isinstance(records, list) and any(isinstance(row, dict) for row in records)
        return lifetime, totals, has_records


def format_history_records_report() -> tuple[str, list[list[Any]]]:
    """Render HTML Lifetime Hall-of-Fame (`🏆 Records`) panel and navigation buttons."""
    from bot.utils.ui_utils import ui_button

    lr, hist, has_records = _lifetime_report_snapshot()
    nav_row = [
        ui_button("📜 History", data="hst_main", style="default"),
        ui_button("📈 Analytics", data="hst_w_all", style="default"),
        ui_button("• 🏆 Records •", data="hst_rec", style="primary"),
    ]
    buttons: list[list[Any]] = [nav_row]

    jobs = _coerce_nonneg_int(lr.get("lifetime_jobs"))
    in_b = _coerce_nonneg_int(lr.get("lifetime_in_bytes"))
    out_b = _coerce_nonneg_int(lr.get("lifetime_out_bytes"))
    # Some legacy records cards are partial even though the cumulative
    # history totals are complete. Use one coherent volume/job snapshot.
    hist_jobs = _coerce_nonneg_int(hist.get("total_jobs"))
    hist_in = _coerce_nonneg_int(hist.get("total_input_bytes"))
    hist_out = _coerce_nonneg_int(hist.get("total_output_bytes"))
    if hist_jobs >= jobs and hist_jobs > 0 and hist_in > 0 and hist_out > 0:
        jobs, in_b, out_b = hist_jobs, hist_in, hist_out
    if jobs <= 0:
        html = (
            "<b>🏆 Lifetime Encode Records</b>\n\n"
            "<i>No completed encodes recorded yet.</i>"
        )
        return html, buttons

    # The legacy lifetime_saved_bytes counter sums positive savings per job.
    # The actual lifetime storage change is the difference between the two
    # cumulative volumes, so growing files must offset shrinking files.
    recorded_savings = _coerce_nonneg_int(lr.get("lifetime_saved_bytes"))
    if in_b > 0 and out_b > 0:
        savings_line = format_storage_change_html(in_b, out_b, savings_label="Total Space Saved")
    elif recorded_savings:
        savings_line = f"• <b>Recorded Savings (net unavailable):</b> <code>{html_escape(_hbs0(recorded_savings))}</code>"
    else:
        savings_line = "• <b>Total Space Saved:</b> <code>—</code>"

    lines = [
        "<b>🏆 Lifetime Encode Records</b>",
        f"• <b>Lifetime Jobs:</b> <code>{jobs}</code>",
        f"• <b>Lifetime Volume:</b> <code>{html_escape(_hbs0(in_b))} → {html_escape(_hbs0(out_b))}</code>",
        savings_line,
        "",
    ]

    best_pct = lr.get("best_savings_pct")
    if isinstance(best_pct, dict) and (pct_value := _parse_finite_float(best_pct.get("value"))) is not None:
        lines.append(
            f"• <b>🥇 Best Compression Ratio:</b> <code>{pct_value:.1f}%</code> "
            f"— <code>{html_escape(str(best_pct.get('name') or 'file')[:36])}</code> "
            f"<i>({html_escape(_fmt_record_date(best_pct.get('ts')))})</i>"
        )
    best_sb = lr.get("best_savings_bytes")
    if isinstance(best_sb, dict):
        byte_pct = _parse_finite_float(best_sb.get("pct"))
        pct_part = f"(<code>{byte_pct:.1f}%</code>) " if byte_pct is not None else ""
        lines.append(
            f"• <b>💎 Largest Byte Reduction:</b> <code>{html_escape(_hbs0(best_sb.get('value')))}</code> "
            f"{pct_part}"
            f"— <code>{html_escape(str(best_sb.get('name') or 'file')[:36])}</code> "
            f"<i>({html_escape(_fmt_record_date(best_sb.get('ts')))})</i>"
        )
    fast = lr.get("fastest_fps")
    if isinstance(fast, dict) and (fps := _coerce_nonneg_float(fast.get("value"))) > 0:
        speed = _coerce_nonneg_float(fast.get("speed_x"))
        spd_part = f" · {speed:.2f}x" if speed > 0 else ""
        lines.append(
            f"• <b>⚡ Fastest Encode:</b> <code>{fps:.1f} fps{html_escape(spd_part)}</code> "
            f"— <code>{html_escape(str(fast.get('name') or 'file')[:36])}</code> "
            f"<i>({html_escape(_fmt_record_date(fast.get('ts')))})</i>"
        )
    big = lr.get("largest_input_bytes")
    if isinstance(big, dict):
        raw_out = big.get("out_bytes")
        big_out = 0 if isinstance(raw_out, bool) else _coerce_nonneg_int(raw_out)
        output_label = _hbs0(big_out) if big_out > 0 else "—"
        lines.append(
            f"• <b>📦 Largest Input File:</b> <code>{html_escape(_hbs0(big.get('value')))}</code> "
            f"→ <code>{html_escape(output_label)}</code> "
            f"— <code>{html_escape(str(big.get('name') or 'file')[:36])}</code> "
            f"<i>({html_escape(_fmt_record_date(big.get('ts')))})</i>"
        )

    if has_records:
        buttons.append([ui_button("📊 Render Compression Chart", data="hst_chart_all", style="success")])
    return "\n".join(lines), buttons


def render_history_chart(out_path: str, window: str = "all", *, now_ts: float | None = None) -> str:
    """Render a dark-theme Pillow bar chart using an appropriate binary size unit."""
    import os

    from PIL import Image, ImageDraw, ImageFont

    st = compute_history_analytics(window, now_ts=now_ts)
    if st["count"] <= 0:
        raise ValueError("No encode history records available for chart.")

    # Choose per-group bars when >= 2 groups exist, else recent 8 individual jobs
    bars: list[tuple[str, int, int]] = []
    measured_groups = [g for g in st["groups"] if g["measured_size_jobs"]]
    if len(measured_groups) >= 2:
        scope = "by Preset / Codec"
        for g in measured_groups[:8]:
            bars.append((str(g["label"])[:14], g["in_bytes"], g["out_bytes"]))
    else:
        scope = "— Recent Measured Jobs"
        # Only the eight most recent measured jobs are drawn. Walk backward
        # and stop once the chart is full, then restore chronological order.
        measured_rows = []
        for r in reversed(st["records"]):
            in_b, out_b = _reported_sizes(r)
            if in_b > 0 and out_b > 0:
                measured_rows.append((r, in_b, out_b))
                if len(measured_rows) == 8:
                    break
        for idx, (r, in_b, out_b) in enumerate(reversed(measured_rows), start=1):
            nm = str(r.get("name") or f"Job {idx}")
            short = (nm[:12] + "…") if len(nm) > 13 else nm
            bars.append((short, in_b, out_b))
    peak_bytes = max((max(raw, encoded) for _, raw, encoded in bars), default=0)
    unit, divisor = next(
        ((label, scale) for label, scale in (
            ("GiB", 1024**3), ("MiB", 1024**2), ("KiB", 1024), ("B", 1)
        ) if peak_bytes >= scale),
        ("B", 1),
    )
    subtitle = f"Raw vs Encoded Size ({unit}) {scope}"
    coverage = st["measured_size_jobs"]
    if coverage:
        delta = st["measured_input_bytes"] - st["measured_output_bytes"]
        storage = f"{'Saved' if delta >= 0 else 'Growth'} {_hbs0(abs(delta))} ({abs(st['saved_pct']):.1f}%)"
    else:
        storage = "Storage change unknown"

    w, h = 960, 520
    img = Image.new("RGB", (w, h), (18, 21, 28))
    try:
        draw = ImageDraw.Draw(img)

        def _font(sz: int):
            for cand in (
                "fonts/Imprima_Love.ttf",
                "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf",
                "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            ):
                if os.path.isfile(cand):
                    try:
                        return ImageFont.truetype(cand, sz)
                    except Exception:
                        pass
            return ImageFont.load_default()

        f_title = _font(22)
        f_sub = _font(14)
        f_lbl = _font(13)

        # Header bar
        draw.rectangle([0, 0, w, 74], fill=(26, 30, 42))
        draw.line([(0, 74), (w, 74)], fill=(48, 56, 76), width=2)
        draw.text((22, 14), f"Encode Analytics ({st['window'].upper()}) — {st['count']} Jobs", font=f_title, fill=(242, 245, 250))
        draw.text(
            (22, 44),
            f"{subtitle}   |   {storage} · {coverage}/{st['count']} size samples",
            font=f_sub,
            fill=(158, 174, 200),
        )

        # Legend
        draw.rectangle([w - 220, 22, w - 204, 36], fill=(92, 134, 214))
        draw.text((w - 196, 21), f"Raw {unit}", font=f_lbl, fill=(220, 228, 240))
        draw.rectangle([w - 115, 22, w - 99, 36], fill=(54, 194, 132))
        draw.text((w - 91, 21), f"Encoded {unit}", font=f_lbl, fill=(220, 228, 240))

        # Plot area
        px1, py1, px2, py2 = 68, 102, w - 34, h - 72
        max_val = peak_bytes / divisor if bars else 1.0
        max_val = max(0.01, max_val * 1.15)

        for step in range(5):
            frac = step / 4.0
            gy = int(py2 - frac * (py2 - py1))
            draw.line([(px1, gy), (px2, gy)], fill=(36, 42, 56), width=1)
            val_txt = f"{max_val * frac:.2f}" if max_val < 10 else f"{max_val * frac:.1f}"
            draw.text((12, gy - 7), val_txt, font=f_lbl, fill=(138, 152, 176))

        n = len(bars)
        slot_w = (px2 - px1) / max(1, n)
        bar_w = max(12, min(36, int(slot_w * 0.32)))

        for idx, (lbl, raw_bytes, enc_bytes) in enumerate(bars):
            cx = int(px1 + (idx + 0.5) * slot_w)
            h_raw = max(2, int((raw_bytes / divisor / max_val) * (py2 - py1)))
            h_enc = max(2, int((enc_bytes / divisor / max_val) * (py2 - py1)))

            draw.rounded_rectangle([cx - bar_w - 3, py2 - h_raw, cx - 3, py2], radius=4, fill=(92, 134, 214))
            draw.rounded_rectangle([cx + 3, py2 - h_enc, cx + bar_w + 3, py2], radius=4, fill=(54, 194, 132))
            try:
                tw = float(draw.textlength(lbl, font=f_lbl))
            except Exception:
                tw = len(lbl) * 7.5
            lbl_x = max(px1, min(int(px2 - tw), int(cx - tw / 2.0)))
            draw.text((lbl_x, py2 + 12), lbl, font=f_lbl, fill=(215, 222, 235))

        os.makedirs(os.path.dirname(os.path.abspath(out_path)) or ".", exist_ok=True)
        img.save(out_path, "PNG", optimize=True)
    finally:
        img.close()
    return out_path


def compute_queue_runway(queue_snapshot, *, throughput_stats, history_entries, window_cfg, now=None, overlap=True) -> dict:
    """Project completions with one lane per stage and a daily encode window."""
    from datetime import UTC, datetime
    from statistics import median

    from bot.utils.time_utils import iter_encode_window_segments
    from bot.workers.auto.schedule import get_display_tz, parse_window_spec

    now = time.time() if now is None else now
    if isinstance(now, datetime):
        now = now.timestamp()
    tz = get_display_tz()
    window = None
    if window_cfg and window_cfg.get("start") and window_cfg.get("end"):
        window = parse_window_spec(f"{window_cfg['start']}-{window_cfg['end']}")
    openings = []
    if window:
        start = datetime.fromtimestamp(now, UTC)
        for opened, closed, is_open in iter_encode_window_segments(start, tz, *window):
            offset = (opened - start).total_seconds()
            if offset >= 48 * 3600:
                break
            if is_open:
                openings.append((offset, (closed - start).total_seconds()))

    def encode_finish(start, duration):
        if not window:
            return start + duration
        for opened, closed in openings:
            start = max(start, opened)
            available = closed - start
            if available <= 0:
                continue
            if duration <= available:
                return start + duration
            duration -= available
            start = closed
        return float("inf")

    throughput = throughput_stats or {}
    counts = []
    rates = []
    for recent, count, rolling, fallback in (
        ("recent_downloads", "dl_samples", "rolling_dl_mbps", 3.0),
        ("recent_uploads", "ul_samples", "rolling_ul_mbps", 2.0),
    ):
        # Forecast only from finite, positive observations in this clock
        # window. A system-clock rollback can leave previously recorded
        # samples in the future; those cannot describe the current window.
        if recent in throughput:
            samples = []
            raw_samples = throughput.get(recent)
            for row in raw_samples if isinstance(raw_samples, (list, tuple)) else ():
                if not isinstance(row, dict):
                    continue
                raw_rate, raw_ts = row.get("mbps"), row.get("ts", now)
                if isinstance(raw_rate, bool) or isinstance(raw_ts, bool):
                    continue
                rate = _parse_finite_float(raw_rate)
                timestamp = _parse_finite_float(raw_ts)
                if rate is not None and rate > 0 and timestamp is not None and now - 86400 <= timestamp <= now:
                    samples.append(rate)
            count_value = len(samples)
            measured = median(samples) if samples else 0.0
        else:
            # Legacy callers may supply aggregate-only numeric strings.
            raw_count, raw_rate = throughput.get(count), throughput.get(rolling)
            count_value = _coerce_nonneg_int(raw_count) if not isinstance(raw_count, bool) else 0
            measured = _coerce_nonneg_float(raw_rate) if not isinstance(raw_rate, bool) else 0.0
            if not measured:
                count_value = 0
        counts.append(count_value)
        rates.append(measured if count_value >= 3 and measured > 0 else fallback)
    cohort = {}
    all_rates = []
    ratios = []
    for row in history_entries:
        if not is_completed_history_record(row):
            continue
        timestamp = parse_history_timestamp(row.get("timestamp", now), tz=tz)
        if timestamp is None or not now - 7 * 86400 <= timestamp <= now:
            continue
        timing = _encode_timing(row)
        if timing:
            media, elapsed = timing
            rate = _coerce_nonneg_float(elapsed / media)
            if rate:
                cohort.setdefault(str(row.get("preset") or ""), []).append(rate)
                all_rates.append(rate)
        in_bytes = _coerce_nonneg_float(row.get("input_bytes"))
        out_bytes = _coerce_nonneg_float(row.get("output_bytes"))
        if in_bytes and out_bytes:
            ratio_sample = _coerce_nonneg_float(out_bytes / in_bytes)
            if ratio_sample:
                ratios.append(ratio_sample)
    typical_rate = median(all_rates) if all_rates else .85
    ratio = median(ratios) if ratios else .65
    cohort_rates = {key: median(values) for key, values in cohort.items()}
    coverage = min(*counts, len(all_rates))
    result = {"sample_coverage": "high" if coverage >= 8 else "medium" if coverage >= 3 else "low"}
    # Snapshot the fields needed to sort the queue by eligibility. Don't
    # calculate encode costs for thousands of jobs outside the 48h horizon.
    # Retain values rather than row references (an iterable may reuse a row).
    jobs = []
    for job in queue_snapshot:
        if not isinstance(job, dict):
            job = {}
        eligible = max(now, _parse_finite_float(job.get("eligible_at")) or now)
        jobs.append((
            eligible, job.get("size_bytes"), job.get("media_seconds"),
            job.get("preset"), job.get("vcodec") or job.get("codec"),
            job.get("height"),
        ))
    jobs.sort(key=lambda job: job[0])
    spans = [0.0] * 4
    # Each scenario has independent stage clocks and completion counts.
    # Advance them together so per-job normalization and timing are shared,
    # stopping when neither scenario can complete another job in the horizon.
    scenarios = [[0.0, 0.0, 0.0, 0, 0, 0],
                 [0.0, 0.0, 0.0, 0, 0, 0]]
    for eligible, raw_size, raw_duration, raw_preset, codec, height in jobs:
        if scenarios[0][2] > 172800 and scenarios[1][2] > 172800:
            break
        size = _coerce_nonneg_float(raw_size) or 1024**3
        duration = max(1, _coerce_nonneg_float(raw_duration) or 1800)
        preset = str(raw_preset or "")
        prediction = bucket_seconds(raw_duration, raw_size, codec, height, preset=preset)
        times = (size / (rates[0] * 1024**2),
                 prediction or duration * cohort_rates.get(preset, typical_rate),
                 size * ratio / (rates[1] * 1024**2))
        if not (math.isfinite(times[0]) and math.isfinite(times[1]) and math.isfinite(times[2])):
            # An unrepresentable stage cannot establish a completion in the
            # finite horizon. Never let NaN leak into the lane clocks.
            times = tuple(value if math.isfinite(value) else math.inf for value in times)
        for idx, factor in ((0, 1.0), (1, 1.4)):
            state = scenarios[idx]
            dl, enc, ul = state[0], state[1], state[2]
            if ul > 172800:
                continue
            dl = max(dl if overlap else ul, eligible - now) + factor * times[0]
            start = max(enc, dl)
            enc = encode_finish(start, factor * times[1])
            ul = max(ul, enc) + factor * times[2]
            state[0], state[1], state[2] = dl, enc, ul
            if idx == 0:
                spans[0] += times[0]
                spans[1] += times[1]
                spans[2] += times[2]
                spans[3] += max(0, min(enc, 172800) - start - times[1])
            if ul > 172800:
                continue
            state[5] += ul <= 172800
            if ul <= 86400:
                state[4] += 1
                if ul <= 43200:
                    state[3] += 1
    for label, state in zip(("typical", "pessimistic"), scenarios):
        for hours, completed in zip((12, 24, 48), state[3:]):
            result[f"{label}_{hours}h"] = completed
    if not all(map(math.isfinite, spans)):
        result["bottleneck_stage"] = "unknown"
        result["bottleneck_share_pct"] = None
        return result
    largest = max(spans)
    index = spans.index(largest)
    result["bottleneck_stage"] = ("download", "encode", "upload", "window")[index]
    total = sum(spans)
    numerator = 100 * largest
    if not total:
        share = 0
    elif math.isfinite(total) and math.isfinite(numerator):
        # Preserve the existing rounding for ordinary forecasts.
        share = round(numerator / total)
    else:
        # Finite spans can still overflow in the sum or multiplication.
        # Dividing by the largest first preserves their relative weights.
        share = round(100 / sum(value / largest for value in spans))
    result["bottleneck_share_pct"] = share
    return result


def compute_recipe_fingerprint(recipe: dict) -> str:
    import hashlib
    import json

    payload = json.dumps(recipe, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(payload.encode()).hexdigest()[:16]


def lookup_exact_variant_receipt(file_unique_id: str, recipe_fp: str, *, bot_id: int | None = None) -> dict | None:
    entry = _get_history_mapping_fast("seen_unique_ids").get(file_unique_id)
    variants = entry.get("variants") if isinstance(entry, dict) else None
    receipt = variants.get(recipe_fp) if isinstance(variants, dict) else None
    if not isinstance(receipt, dict) or receipt.get("recipe_fp") != recipe_fp or receipt.get("is_split") is not False:
        return None
    if bot_id is not None and str(receipt.get("bot_id")) != str(bot_id):
        return None
    return dict(receipt)


def search_history(query, owner=False, chat_id=None):
    """Only display links to the originating chat or an owner in a private chat."""
    import math

    terms = []
    filters = {}
    page = 1
    for token in query.casefold().split():
        key, sep, value = token.partition(":")
        if not sep or key not in (
            "cat",
            "preset",
            "min_saved",
            "max_ssim",
            "remux",
            "page",
        ):
            terms.append(token)
            continue
        try:
            if not value:
                raise ValueError
            if key == "page":
                page = int(value)
                if page < 1:
                    raise ValueError
                continue
            if key in ("min_saved", "max_ssim"):
                value = float(value.removesuffix("%") if key == "min_saved" else value)
                if not math.isfinite(value) or (
                    key == "max_ssim" and not 0 <= value <= 1
                ):
                    raise ValueError
            if key == "remux" and value not in ("yes", "no"):
                raise ValueError
            filters[key] = value
        except ValueError:
            return f"Invalid history filter {key}"
    if not terms and not filters:
        return "Usage: /history search &lt;query&gt;"
    lines = []
    current = 1
    for r in reversed(retained_history_records_snapshot()):
        if not is_completed_history_record(r):
            continue
        if any(
            k in filters and str(r.get(field) or "").casefold() != filters[k]
            for k, field in (("cat", "category"), ("preset", "preset"))
        ):
            continue
        if "remux" in filters and r.get("remuxed") is not (filters["remux"] == "yes"):
            continue
        saved = _reported_float(r.get("saved_pct"))
        if saved is not None and saved > 100:
            saved = None
        if "min_saved" in filters and (saved is None or saved < filters["min_saved"]):
            continue
        if "max_ssim" in filters:
            ssim = _reported_float(r.get("ssim"))
            if ssim is None or not 0 <= ssim <= filters["max_ssim"]:
                continue
        if terms:
            hay = " ".join(
                str(r.get(k) or "") for k in ("title", "name", "preset", "category")
            ).casefold()
            if not all(term in hay for term in terms):
                continue
        label = html_escape(str(r.get("name", ""))[:90])
        saving_label = f"{r.get('saved_pct')}%" if saved is not None else "—"
        row = f"{label} · {html_escape(str(r.get('preset') or '-'))} · {html_escape(str(r.get('category') or '-'))} · {saving_label}"
        for key in ("source", "output"):
            if r.get(key + "_link") and (
                r.get(key + "_chat") == chat_id or (owner and (chat_id or 0) > 0)
            ):
                row += " " + html_escape(r[key + "_link"])
        if len(lines) >= 10 or sum(map(len, lines)) + len(row) > 3500:
            if current == page:
                lines.append(f"Next · page:{page + 1}")
                break
            current += 1
            lines = []
        lines.append(row)
    return (
        "\n".join(lines) if lines and current == page else "No matching completed jobs."
    )


def preflight_history_snapshot():
    """Read a constant-sized recent sample without normalizing the ledger."""
    today = datetime.now(get_display_tz()).date()
    with _history_thread_lock:
        history = getattr(_bot, "encode_history", {})
        if not isinstance(history, dict):
            return (), ()
        records, daily = history.get("records"), history.get("daily_history")
        rows = tuple(records[-128:]) if isinstance(records, list) else ()
        days = tuple(daily.get((today - timedelta(days=i)).isoformat()) for i in range(14)) if isinstance(daily, dict) else ()
        return rows, days
