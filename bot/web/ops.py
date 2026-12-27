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
from bot.utils.smart_ops import benchmarks
from bot.utils.time_utils import get_display_tz
from bot.workers.auto import maintenance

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


def _measured_saved_pct(in_b: int, out_b: int) -> float | None:
    if in_b <= 0 or out_b <= 0:
        return None
    try:
        return _finite_float((in_b - out_b) / in_b * 100.0)
    except OverflowError:
        return None


def _legacy_saved_pct(rec: dict[str, Any]) -> float | None:
    reported = _finite_float(rec.get("saved_pct"))
    return reported if reported is not None and reported <= 100 else None


def _saved_pct(rec: dict[str, Any]) -> float | None:
    measured = _measured_saved_pct(
        _nonneg_int(rec.get("input_bytes")), _nonneg_int(rec.get("output_bytes"))
    )
    return measured if measured is not None else _legacy_saved_pct(rec)


def _history_display_value(rec: dict[str, Any], key: str) -> Any:
    val = rec.get(key)
    if key == "saved_pct":
        measured = _measured_saved_pct(
            _nonneg_int(rec.get("input_bytes")), _nonneg_int(rec.get("output_bytes"))
        )
        return round(measured, 2) if measured is not None else _legacy_saved_pct(rec)
    if key in ("input_bytes", "output_bytes"):
        finite = _finite_float(val)
        if finite is None or finite < 0:
            return None
        try:
            return int(val)
        except (TypeError, ValueError, OverflowError):
            return None
    if key in ("ssim", "psnr", "crf", "media_seconds", "encode_seconds"):
        num = _finite_float(val)
        if key in ("media_seconds", "encode_seconds") and num is not None and num < 0:
            return None
        return num
    if key == "timestamp":
        num = _finite_float(val)
        if num is not None:
            return num if num > 0 else None
        # Legacy naive ISO timestamps are interpreted in the configured display
        # timezone by sorting and daily aggregation. Make that timezone explicit
        # so a browser in another timezone (or a CSV reader) sees the same instant.
        if isinstance(val, str):
            try:
                dt = datetime.fromisoformat(val.strip())
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=get_display_tz())
                stamp = dt.timestamp()
                if not math.isfinite(stamp) or stamp <= 0:
                    return None
                # Browser ISO parsing requires minute-aligned UTC offsets.
                offset = dt.utcoffset()
                if offset is not None and offset.total_seconds() % 60:
                    dt = dt.astimezone(UTC)
                return dt.isoformat()
            except (OSError, OverflowError, ValueError):
                return None
        return None
    return None if isinstance(val, float) and not math.isfinite(val) else val


def _filter_sort_history(records: list[dict[str, Any]], query) -> list[dict[str, Any]]:
    term = query.get("q", "").strip().casefold()[:128]
    f_preset = query.get("preset", "").strip().casefold()[:64]
    f_codec = query.get("codec", "").strip().casefold()[:64]
    f_category = query.get("category", "").strip().casefold()[:64]
    sort_by = query.get("sort", "newest").strip().lower()

    matches = []
    for r in reversed(records):
        if not isinstance(r, dict):
            continue
        if term and not any(
            term in str(r.get(k) or "").casefold()
            for k in ("name", "preset", "category", "codec")
        ):
            continue
        if f_preset and str(r.get("preset") or "").strip().casefold() != f_preset:
            continue
        if f_codec and str(r.get("codec") or "").strip().casefold() != f_codec:
            continue
        if f_category and str(r.get("category") or "").strip().casefold() != f_category:
            continue
        matches.append(r)

    if sort_by == "saved_pct":
        def _saved_key(r):
            value = _saved_pct(r)
            # All measured/reported percentages are finite; a scalar
            # sentinel preserves missing-last and stable ties without one
            # tuple allocation for every retained history row.
            return value if value is not None else -math.inf

        matches.sort(key=_saved_key, reverse=True)
    elif sort_by == "size":
        matches.sort(key=lambda r: _nonneg_int(r.get("input_bytes")), reverse=True)
    elif sort_by == "ssim":
        def _ssim_key(r):
            sv = _finite_float(r.get("ssim"))
            return sv if sv is not None else -math.inf

        matches.sort(key=_ssim_key, reverse=True)
    else:
        tz = get_display_tz()
        matches.sort(
            key=lambda r: history_utils.parse_history_timestamp(r.get("timestamp"), tz=tz) or 0.0,
            reverse=True,
        )
    return matches


def _build_lifetime_summary(
    history: dict[str, Any], records: list[dict[str, Any]]
) -> dict[str, int]:
    # history_snapshot has already removed malformed rows.
    lr = history.get("lifetime_records") if isinstance(history.get("lifetime_records"), dict) else {}
    retained_count = len(records)
    raw_total_jobs = history.get("total_jobs")
    raw_total_in = history.get("total_input_bytes")
    raw_total_out = history.get("total_output_bytes")
    has_totals = (
        raw_total_jobs is not None
        or raw_total_in is not None
        or raw_total_out is not None
    )
    if has_totals:
        life_jobs = max(
            _nonneg_int(raw_total_jobs),
            _nonneg_int(lr.get("lifetime_jobs")),
            retained_count,
        )
        life_in = (
            _nonneg_int(raw_total_in)
            if raw_total_in is not None
            else _nonneg_int(lr.get("lifetime_in_bytes"))
        )
        life_out = (
            _nonneg_int(raw_total_out)
            if raw_total_out is not None
            else _nonneg_int(lr.get("lifetime_out_bytes"))
        )
    elif lr:
        life_jobs = max(_nonneg_int(lr.get("lifetime_jobs")), retained_count)
        life_in = _nonneg_int(lr.get("lifetime_in_bytes"))
        life_out = _nonneg_int(lr.get("lifetime_out_bytes"))
    else:
        life_jobs = retained_count
        life_in = 0
        life_out = 0
    if life_in == 0 and life_out == 0 and retained_count > 0:
        for row in records:
            life_in += _nonneg_int(row.get("input_bytes"))
            life_out += _nonneg_int(row.get("output_bytes"))
    return {
        "total_jobs": life_jobs,
        "total_input_bytes": life_in,
        "total_output_bytes": life_out,
        "total_saved_bytes": life_in - life_out,
        "retained_records": retained_count,
        "max_records": history_utils.get_max_history_records(),
    }


_CSV_FORMULA_TRIGGERS = ("=", "+", "-", "@")
_CSV_LEADING_STRIP = " \t\r\n\x0b\x0c\ufeff\u2028\u2029\x00\x01\x02\x03\x04\x05\x06\x07\x08\x0e\x0f\x10\x11\x12\x13\x14\x15\x16\x17\x18\x19\x1a\x1b\x1c\x1d\x1e\x1f"


def _csv_safe_cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        if isinstance(value, float) and not math.isfinite(value):
            return ""
        return str(value)
    text = str(value)
    stripped = text.lstrip(_CSV_LEADING_STRIP)
    if (
        (text and text[0] in ("\t", "\r", "\n", "\x0b", "\x0c"))
        or (stripped and stripped[0] in _CSV_FORMULA_TRIGGERS)
    ):
        return "'" + text
    return text


def history_export_csv(query) -> tuple[bytes, str, int]:
    """Serialize all matching filtered history records to formula-safe UTF-8 CSV."""
    history = history_utils.dashboard_history_snapshot()
    records = history["records"]
    matches = _filter_sort_history(records, query)
    # Encode CSV rows incrementally into the response buffer instead of
    # materializing one potentially widened Unicode string and then a second
    # complete UTF-8 payload. Keep the CSV dialect and cell projection intact.
    with io.BytesIO() as buf, io.TextIOWrapper(buf, encoding="utf-8", newline="") as text:
        writer = csv.writer(text, lineterminator="\r\n", quoting=csv.QUOTE_MINIMAL)
        writer.writerow(HISTORY_CSV_COLUMNS)
        for rec in matches:
            row = []
            for col in HISTORY_CSV_COLUMNS:
                row.append(_csv_safe_cell(_history_display_value(rec, col)))
            writer.writerow(row)
        text.flush()
        payload = buf.getvalue()
    filename = f"enc-v2-history-{datetime.now(UTC):%Y-%m-%d}.csv"
    return payload, filename, len(matches)


@dataclass(frozen=True, slots=True)
class _OverviewDailyCache:
    key: tuple
    computed_at: float
    next_future: float
    series: tuple[dict[str, Any], ...]


_overview_daily_cache: _OverviewDailyCache | None = None
_overview_daily_lock = threading.Lock()


def _daily_completed(row: Any) -> bool:
    """Match completed-history reporting; legacy rows need no status field."""
    return (
        isinstance(row, dict)
        and row.get("status", "completed") in ("completed", "success")
        and row.get("success") is not False
        and not row.get("quarantined")
    )


def _daily_utc_floor(oldest_day):
    # Every supported timezone offset is strictly less than 24 hours.
    # Values earlier than this conservative UTC floor cannot contribute
    # to the oldest displayed local day, even around a DST transition.
    return datetime.combine(oldest_day, datetime.min.time(), tzinfo=UTC).timestamp() - 86400


def _overview_daily_signature(records, daily_meta, daily_history, *, utc_floor):
    """Identify only the fields that contribute to daily charts.

    Include the timestamp type (bool and int compare equal in Python).
    Unusual legacy objects fall back to the normal uncached path.
    """
    if len(records) > history_utils.MAX_HISTORY_RECORDS_LIMIT:
        return None
    rows = []
    for row in records:
        if not _daily_completed(row):
            continue
        timestamp = row.get("timestamp")
        kind = type(timestamp)
        # Old numeric epochs need neither size normalization nor a cache-key
        # tuple. Keep all ambiguous/legacy timestamps and future-dated rows.
        if kind is int or kind is float:
            if timestamp < utc_floor:
                continue
        elif timestamp is not None and kind not in (str, bool):
            return None
        rows.append((
            kind, timestamp,
            _nonneg_int(row.get("input_bytes")), _nonneg_int(row.get("output_bytes")),
        ))
    try:
        rollups = json.dumps((daily_meta, daily_history), separators=(",", ":")).encode()
    except (TypeError, ValueError, OverflowError, RecursionError):
        return None
    return tuple(rows), hashlib.sha256(rollups).digest()


def overview_daily_series(records, daily_meta=None, *, daily_history=None):
    """Reuse the shared 14-day chart across dashboard reads.

    A single bounded snapshot keeps only metric fields and derived buckets.
    Recompute on history or rollup changes, local day/timezone changes,
    backwards clock movement, or when a future-dated record becomes current.
    """
    global _overview_daily_cache
    now = datetime.now(get_display_tz())
    now_ts = now.timestamp()
    signature = _overview_daily_signature(
        records, daily_meta, daily_history,
        utc_floor=_daily_utc_floor(now.date() - timedelta(days=13)),
    )
    if signature is None:
        return daily_series(records, daily_meta, daily_history=daily_history, days=14, _now=now)
    key = (now.tzinfo, now.date(), signature)
    with _overview_daily_lock:
        cached = _overview_daily_cache
        if cached is not None and cached.key == key and cached.computed_at <= now_ts < cached.next_future:
            return [dict(row) for row in cached.series]
        future: list[float] = []
        series = daily_series(
            records, daily_meta, daily_history=daily_history, days=14,
            _now=now, _next_future=future,
        )
        _overview_daily_cache = _OverviewDailyCache(
            key, now_ts, future[0] if future else math.inf,
            tuple(dict(row) for row in series),
        )
        return series


def daily_series(
    records: list[dict[str, Any]],
    daily_meta: Any = None,
    *,
    daily_history: Any = None,
    days: int = 14,
    _now: datetime | None = None,
    _next_future: list[float] | None = None,
) -> list[dict[str, Any]]:
    """Build an ordered `days`-length daily compression series ending today."""
    tz = _now.tzinfo if _now is not None else get_display_tz()
    now = _now if _now is not None else datetime.now(tz)
    today = now.date()
    end = now.timestamp()
    if days <= 0:
        return []
    oldest_day = today - timedelta(days=days - 1)
    # Every Python timezone offset is strictly less than 24 hours. A record
    # earlier than this conservative UTC floor cannot be on any displayed
    # local day, including during a DST transition or a skipped local date.
    # Avoid doing a timezone conversion for every old retained history row.
    utc_floor = _daily_utc_floor(oldest_day)
    buckets: dict[str, dict[str, Any]] = {}
    for offset in range(days - 1, -1, -1):
        d_str = (today - timedelta(days=offset)).isoformat()
        buckets[d_str] = {
            "date": d_str,
            "input_bytes": 0,
            "output_bytes": 0,
            "saved_bytes": 0,
            "saved_gb": 0.0,
            "jobs": 0,
        }

    for rec in records:
        if not _daily_completed(rec):
            continue
        ts = history_utils.parse_history_timestamp(rec.get("timestamp"), tz=tz)
        if ts is None or ts < utc_floor:
            continue
        if ts > end:
            if _next_future is not None and (not _next_future or ts < _next_future[0]):
                _next_future[:] = [ts]
            continue
        try:
            d_str = datetime.fromtimestamp(ts, tz=tz).date().isoformat()
        except (OSError, OverflowError, ValueError):
            continue
        bucket = buckets.get(d_str)
        if bucket is None:
            continue
        bucket["input_bytes"] += _nonneg_int(rec.get("input_bytes"))
        bucket["output_bytes"] += _nonneg_int(rec.get("output_bytes"))
        bucket["jobs"] += 1

    saved_only: dict[str, tuple[int, int]] = {}

    def _merge_day(d_key: str, entry: dict[str, Any]) -> None:
        bucket = buckets.get(d_key)
        if bucket is None:
            return
        d_in = _nonneg_int(entry.get("input_bytes"))
        d_out = _nonneg_int(entry.get("output_bytes"))
        d_saved = entry.get("saved_bytes")
        d_jobs = _nonneg_int(entry.get("jobs"))
        # A legacy row that only knows the savings must not invent an
        # original/output size or override actual byte totals.
        legacy_saved = _finite_float(d_saved)
        if d_in == 0 and d_out == 0:
            if legacy_saved:
                try:
                    saved_value = int(d_saved)
                except (TypeError, ValueError, OverflowError):
                    saved_value = int(legacy_saved)
                previous = saved_only.get(d_key)
                if saved_value and (previous is None or d_jobs >= previous[0]):
                    saved_only[d_key] = (d_jobs, saved_value)
        elif d_in > bucket["input_bytes"] or (
            d_in == bucket["input_bytes"]
            and (d_jobs > bucket["jobs"] or (not bucket["output_bytes"] and d_out > 0))
        ):
            bucket["input_bytes"] = d_in
            bucket["output_bytes"] = d_out
        bucket["jobs"] = max(bucket["jobs"], d_jobs)

    if isinstance(daily_history, dict):
        for d_key, entry in daily_history.items():
            if isinstance(entry, dict):
                _merge_day(str(d_key), entry)

    if isinstance(daily_meta, dict):
        if "midnight" in daily_meta:
            mid = history_utils.parse_history_timestamp(daily_meta.get("midnight"), tz=tz)
            if mid is not None:
                try:
                    d_key = datetime.fromtimestamp(mid, tz=tz).date().isoformat()
                    _merge_day(d_key, daily_meta)
                except (OSError, OverflowError, ValueError):
                    pass
        else:
            for d_key, entry in daily_meta.items():
                if isinstance(entry, dict):
                    _merge_day(str(d_key), entry)
    elif isinstance(daily_meta, list):
        for entry in daily_meta:
            if isinstance(entry, dict) and entry.get("date"):
                _merge_day(str(entry["date"]), entry)

    result = []
    for bucket in buckets.values():
        saved_b = bucket["input_bytes"] - bucket["output_bytes"]
        if not bucket["input_bytes"] and not bucket["output_bytes"] and bucket["date"] in saved_only:
            saved_b = saved_only[bucket["date"]][1]
            bucket["input_bytes"] = bucket["output_bytes"] = None
        bucket["saved_bytes"] = saved_b
        bucket["saved_gb"] = round(saved_b / 1e9, 3)
        result.append(bucket)
    return result


def today_summary(
    records: list[dict[str, Any]],
    daily_meta: Any = None,
    *,
    daily_history: Any = None,
    today_bucket: dict[str, Any] | None = None,
) -> dict[str, Any]:
    # Use the exact same local-day aggregation as the chart. Overview already
    # computes that chart, so it passes the last bucket instead of rescanning.
    bucket = today_bucket if today_bucket is not None else daily_series(
        records, daily_meta, daily_history=daily_history, days=1
    )[-1]
    in_b = bucket["input_bytes"]
    out_b = bucket["output_bytes"]
    saved_b = bucket["saved_bytes"]
    avg_pct = round(saved_b * 100.0 / in_b, 1) if in_b else None
    return {
        "jobs": bucket["jobs"],
        "input_bytes": in_b,
        "output_bytes": out_b,
        "saved_bytes": saved_b,
        "avg_savings_pct": avg_pct,
    }


def history_snapshot(query, history_keys: tuple[str, ...]) -> dict[str, Any]:
    from .media import history_has_original, history_id

    history = history_utils.dashboard_history_snapshot()
    records = [row for row in history["records"] if isinstance(row, dict)]
    page = max(1, int(query.get("page", 1)))

    presets, codecs, categories = set(), set(), set()
    for row in records:
        if preset := str(row.get("preset") or "").strip():
            presets.add(preset)
        if codec := str(row.get("codec") or "").strip():
            codecs.add(codec)
        if category := str(row.get("category") or "").strip():
            categories.add(category)
    facets = {"presets": sorted(presets), "codecs": sorted(codecs), "categories": sorted(categories)}

    matches = _filter_sort_history(records, query)
    page_size = 50
    page = min(page, max(1, (len(matches) + page_size - 1) // page_size))

    # One normalization pass for the filtered summary. Keep the original
    # numeric semantics and list order for statistics.mean, including legacy rows.
    total_in = total_out = remux_count = fallback_count = 0
    measured_in = measured_out = measured_jobs = 0
    # Store numeric samples compactly while retaining statistics.mean's
    # original precision and rounding behavior for legacy reports.
    pct_vals, ssim_vals = array("d"), array("d")
    for row in matches:
        in_b = _nonneg_int(row.get("input_bytes"))
        out_b = _nonneg_int(row.get("output_bytes"))
        total_in += in_b
        total_out += out_b
        # A completed video should have positive input and output sizes. Legacy
        # missing/zero fields cannot establish a real storage saving or growth.
        if in_b > 0 and out_b > 0:
            measured_jobs += 1
            measured_in += in_b
            measured_out += out_b
        pct = _measured_saved_pct(in_b, out_b)
        if pct is None:
            pct = _legacy_saved_pct(row)
        if pct is not None:
            pct_vals.append(pct)
        if (ssim := _finite_float(row.get("ssim"))) is not None:
            ssim_vals.append(ssim)
        remux_count += bool(row.get("remuxed"))
        fallback_count += bool(row.get("fallback"))
    total_saved = total_in - total_out
    summary = {
        "total_jobs": len(matches),
        "total_input_gb": round(total_in / 1e9, 3),
        "total_output_gb": round(total_out / 1e9, 3),
        "total_saved_gb": round(total_saved / 1e9, 3),
        "total_input_bytes": total_in,
        "total_output_bytes": total_out,
        "total_saved_bytes": total_saved,
        "measured_size_jobs": measured_jobs,
        "measured_input_bytes": measured_in if measured_jobs else None,
        "measured_output_bytes": measured_out if measured_jobs else None,
        "measured_saved_bytes": measured_in - measured_out if measured_jobs else None,
        "avg_savings_pct": round(mean(pct_vals), 1) if pct_vals else None,
        "avg_ssim": round(mean(ssim_vals), 4) if ssim_vals else None,
        "remux_count": remux_count,
        "fallback_count": fallback_count,
    }

    return {
        "total": len(matches),
        "page": page,
        "items": [
            {
                k: _history_display_value(r, k) for k in history_keys
            } | {"history_id": history_id(r), "has_original_source": history_has_original(r)}
            for r in matches[(page - 1) * page_size : page * page_size]
        ],
        "summary": summary,
        "wrapped_report_enabled": bool(getattr(_bot, "wrapped_report_enabled", getattr(conf, "wrapped_report_enabled", False))),
        "job_timeline_enabled": bool(getattr(_bot, "job_timeline_enabled", getattr(conf, "job_timeline_enabled", False))),
        "storyboard_enabled": bool(getattr(_bot, "storyboard_enabled", getattr(conf, "storyboard_enabled", False))),
        "lifetime": _build_lifetime_summary(history, records),
        "daily": overview_daily_series(
            records,
            history.get("daily"),
            daily_history=history.get("daily_history"),
        ),
        "facets": facets,
    }


def presets_snapshot(records: list[dict[str, Any]]) -> dict[str, Any]:
    loaded = preset_utils.load_presets()
    bench_items = benchmarks(records)
    bench_by_name = {row["preset"]: row for row in bench_items}
    active = active_preset_info(loaded)
    active_cmd = active["command"]
    catalog = [
        {
            "name": name,
            "command": entry["command"],
            "description": entry.get("description", ""),
            "summary": entry["summary"],
            "builtin": bool(entry.get("builtin")),
            "custom": bool(entry.get("custom")),
            "active": bool(active_cmd and entry["command"].strip() == active_cmd),
            "metrics": bench_by_name.get(name),
        }
        for name, entry in loaded.items()
    ]
    return {
        "presets": list(loaded),
        "items": bench_items,
        "active": active,
        "catalog": catalog,
    }


async def preset_action(action: str, data: dict[str, Any]) -> dict[str, Any]:
    if action == "activate":
        name = data.get("name")
        if not isinstance(name, str) or not name.strip():
            raise APIError("Preset name is required", 400)
        try:
            entry = await preset_utils.activate_preset(name)
        except KeyError as exc:
            raise APIError(str(exc), 404) from None
        return {"ok": True, "preset": entry}

    if action == "save":
        name = data.get("name")
        command = data.get("command")
        description = data.get("description")
        if description is None:
            description = ""
        if (
            not isinstance(name, str)
            or not isinstance(command, str)
            or not isinstance(description, str)
            or not command.strip()
        ):
            raise APIError("Preset name and FFmpeg command are required", 400)
        try:
            norm_name = preset_utils.normalize_preset_name(name)
        except ValueError as exc:
            raise APIError(str(exc), 400) from None
        from bot.workers.encoders.encode import sanitize_ffmpeg_template

        norm_cmd = sanitize_ffmpeg_template(command)
        ok, _elapsed, detail = await preset_utils.validate_ffmpeg_template(norm_cmd)
        if not ok:
            raise APIError(detail, 400)
        try:
            entry = await backup_utils.change_config(
                "presets", preset_utils.save_preset, norm_name, norm_cmd, description=description.strip()
            )
        except ValueError as exc:
            raise APIError(str(exc), 400) from None
        return {"ok": True, "preset": entry, "validation": detail, "durability": db_utils.mongo_mirror_status("presets")}

    if action == "delete":
        if data.get("confirm") is not True:
            raise APIError("Confirmation required", 400)
        name = data.get("name")
        if not isinstance(name, str) or not name.strip():
            raise APIError("Preset name is required", 400)
        try:
            norm_name = preset_utils.normalize_preset_name(name)
        except ValueError as exc:
            raise APIError(str(exc), 400) from None
        def delete():
            if not preset_utils.delete_preset(norm_name):
                raise APIError(f"Preset {norm_name!r} not found", 404)

        await backup_utils.change_config("presets", delete)
        return {"ok": True, "name": norm_name, "durability": db_utils.mongo_mirror_status("presets")}

    raise web.HTTPNotFound()


def autorules_snapshot() -> dict[str, Any]:
    rules = autorule_utils.load_autorules()
    return {
        "revision": autorule_utils.autorule_revision(rules),
        "total": len(rules),
        "items": [
            {
                "index": idx,
                "summary": autorule_utils.format_rule_summary(rule),
                "raw": rule.get("raw") or autorule_utils.format_rule_summary(rule),
                "matchers": rule.get("matchers") or {},
                "actions": rule.get("actions") or {},
                "needs_probe": autorule_utils.rule_has_probe_matchers(rule),
                "created_at": rule.get("created_at"),
            }
            for idx, rule in enumerate(rules, start=1)
        ],
    }


def autorule_action(action: str, data: dict[str, Any]) -> dict[str, Any]:
    if action == "add":
        spec = data.get("spec")
        if not isinstance(spec, str) or not spec.strip():
            raise APIError("Rule specification is required", 400)
        try:
            idx, rule = autorule_utils.add_autorule(spec)
        except ValueError as exc:
            raise APIError(str(exc), 400) from None
        return {
            "ok": True,
            "index": idx,
            "summary": autorule_utils.format_rule_summary(rule),
            "needs_probe": autorule_utils.rule_has_probe_matchers(rule),
        }

    if action == "delete":
        if data.get("confirm") is not True:
            raise APIError("Confirmation required", 400)
        raw_idx = data.get("index")
        if isinstance(raw_idx, bool) or not isinstance(raw_idx, int) or raw_idx < 1:
            raise APIError("Valid 1-based rule index is required", 400)
        expected_revision = data.get("revision")
        if "revision" in data and (not isinstance(expected_revision, str) or not expected_revision):
            raise APIError("Valid autorule revision is required", 400)
        try:
            removed = autorule_utils.delete_autorule(raw_idx, expected_revision=expected_revision)
        except autorule_utils.AutoruleRevisionConflict as exc:
            raise APIError(str(exc), 409) from None
        except IndexError as exc:
            raise APIError(str(exc), 404) from None
        return {
            "ok": True,
            "removed": autorule_utils.format_rule_summary(removed),
        }

    raise web.HTTPNotFound()


def quarantine_snapshot() -> dict[str, Any]:
    held = quarantine_utils.held_rows()
    items = []
    for k, v in held.items():
        rec = v["record"]
        grp = quarantine_utils.error_group(rec)
        items.append(
            {
                "id": k,
                "name": rec["name"],
                "count": v["count"],
                "reason": grp,
                "error_group": grp,
                "error_message": str(rec.get("reason") or "")[:300],
                "err_type": rec.get("err_type"),
                "timestamp": rec.get("timestamp") or rec.get("failed_at"),
            }
        )
    return {"revision": quarantine_utils.revision(held), "items": items}


async def quarantine_action(action: str, data: dict[str, Any]) -> dict[str, Any]:
    held = quarantine_utils.held_rows()
    rev = quarantine_utils.revision(held)
    if action in ("replay_all", "clear_all"):
        if data.get("confirm") is not True:
            raise web.HTTPBadRequest()
        if data.get("revision") != rev or not held:
            raise web.HTTPConflict()
        args = (
            ["replay", "all"]
            if action == "replay_all"
            else ["quarantine", "clear", "all", "confirm"]
        )
        result = await quarantine_utils.command(args)
        if str(result).startswith("Queue save failed"):
            raise APIError(result, 503)
        return {"ok": True, "message": result}

    if action not in ("replay", "clear"):
        raise web.HTTPNotFound()

    target = data.get("id")
    if data.get("revision") != rev or target not in held:
        raise web.HTTPConflict()
    if action == "clear" and data.get("confirm") is not True:
        raise web.HTTPBadRequest()
    args = (
        ["replay", target]
        if action == "replay"
        else ["quarantine", "clear", target]
    )
    result = await quarantine_utils.command(args)
    if str(result).startswith("Queue save failed"):
        raise APIError(result, 503)
    if target in quarantine_utils.held_rows():
        raise web.HTTPConflict()
    return {"message": result}


def live_logs_since(since_seq: int = 0, limit: int = 100) -> tuple[list[dict[str, Any]], int]:
    entries = log_utils.get_recent_live_logs(limit=limit, since_seq=since_seq)
    # Advance only to a message included in this snapshot. A concurrent
    # logger can append a newer sequence after get_recent_live_logs returns.
    seq = int(entries[-1]["seq"]) if entries else since_seq
    return entries, seq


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

    return {
        "errors": list(reversed(error_logs[-50:])),
        "error_count": len(error_logs),
        "logs": live_logs,
        "log_count": len(live_logs),
        "log_seq": log_seq,
        "quarantine_count": len(quarantine_utils.held_rows()),
        "uptime_seconds": round(max(0.0, time.time() - botStartTime), 1),
        "active_preset": active_preset_info(),
        "last_backup_at": last_backup,
        "last_cleanup_at": _last_cleanup_at,
        "db_mode": "MongoDB" if getattr(conf, "DATABASE_URL", None) else "SQLite / Local",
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
            count, size = await asyncio.to_thread(
                os_utils.clean_inactive_workspace_dirs,
                preserve_journal=True,
                min_age=3600,
            )
            extra, more = await asyncio.to_thread(
                os_utils.cleanup_safe_temp_files, 3600.0
            )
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
            return await asyncio.to_thread(start_tracemalloc, nframe=nframe, ttl_s=ttl_s)
        if sub == "snapshot":
            top = data.get("top", 20)
            return await asyncio.to_thread(snapshot_tracemalloc, top=top)
        if sub == "stop":
            return await asyncio.to_thread(stop_tracemalloc)
        raise APIError("action must be 'start', 'snapshot', or 'stop'", 400)

    raise web.HTTPNotFound()


def _reject_non_finite_json(token: str) -> None:
    raise ValueError(f"Non-finite JSON constant not allowed: {token!r}")


def _parse_finite_json_float(token: str) -> float:
    value = float(token)
    if not math.isfinite(value):
        raise ValueError("Non-finite JSON number not allowed")
    return value


async def build_gzip_backup_with_warnings() -> tuple[bytes, str, list[str]]:
    import tempfile

    from bot.utils.file_io import file_io

    global _last_backup_at
    if maintenance._backup_lock.locked():
        raise APIError("Backup generation already in progress", 409)
    async with maintenance._backup_lock:
        payload = await db_utils.export_portable_backup()

        def _pack(data: dict[str, Any]) -> bytes:
            with tempfile.SpooledTemporaryFile(max_size=512 * 1024) as spooled:
                expanded_bytes = 0
                with gzip.GzipFile(fileobj=spooled, mode="wb", compresslevel=5) as gz:
                    for encoded in backup_utils.iter_backup_bytes(data, allow_nan=False):
                        expanded_bytes += len(encoded)
                        gz.write(encoded)
                compressed_bytes = spooled.tell()
                if expanded_bytes > _MAX_BACKUP:
                    raise APIError(
                        f"Backup expands to {expanded_bytes} bytes, above the dashboard restore limit of "
                        f"{_MAX_BACKUP}. Use /qexport for Telegram recovery.", 413
                    )
                if compressed_bytes > _MAX_BACKUP - _RESTORE_MULTIPART_RESERVE:
                    raise APIError(
                        f"Compressed backup is {compressed_bytes} bytes and exceeds the dashboard multipart "
                        f"budget of {_MAX_BACKUP - _RESTORE_MULTIPART_RESERVE}. Use /qexport for Telegram recovery.",
                        413,
                    )
                spooled.seek(0)
                return spooled.read()

        warnings = list(payload.get("export_warnings") or [])
        # Keep backup admission until compression stops, even if the
        # request disconnects. A cancelled await cannot stop a thread.
        compressed = await file_io(_pack, payload)
        del payload
        stamp = datetime.now(UTC)
        _last_backup_at = stamp.isoformat()
        filename = f"enc-v2-backup-{stamp:%Y%m%d-%H%M%S}.json.gz"
        if warnings:
            from bot import LOGS

            LOGS.warning(
                "[backup] Exported %s with %d warning(s): %s",
                filename,
                len(warnings),
                "; ".join(warnings[:3]),
            )
        from bot.utils.telemetry import reclaim_memory

        await asyncio.to_thread(reclaim_memory, "post_backup")
        return compressed, filename, warnings


async def build_gzip_backup() -> tuple[bytes, str]:
    compressed, filename, _ = await build_gzip_backup_with_warnings()
    return compressed, filename


_MAX_BACKUP = 8 << 20
_RESTORE_MULTIPART_RESERVE = 4096
_RESTORE_CHUNK_BYTES = 65536


def _decode_backup(content, filename):
    import io
    import json
    import zlib

    try:
        if filename.endswith(".json.gz"):
            with gzip.GzipFile(fileobj=io.BytesIO(content)) as stream:
                content = stream.read(_MAX_BACKUP + 1)
        if len(content) > _MAX_BACKUP:
            raise APIError("Expanded backup exceeds 8 MiB", 413)
        raw = json.loads(
            content.decode("utf-8-sig"), parse_constant=_reject_non_finite_json,
            parse_float=_parse_finite_json_float,
        )
        valid, error, bundle = backup_utils.validate_backup_payload(raw)
    except (OSError, EOFError, zlib.error, RecursionError, ValueError, TypeError) as exc:
        raise APIError("Invalid JSON or gzip backup") from exc
    if not valid:
        raise APIError(error)
    return bundle


async def _read_part_bounded(part, max_bytes: int) -> bytes:
    buf = bytearray()
    while True:
        chunk = await part.read_chunk(_RESTORE_CHUNK_BYTES)
        if not chunk:
            break
        if len(buf) + len(chunk) > max_bytes:
            raise APIError("Provide an upload of at most 8 MiB", 413)
        buf.extend(chunk)
    return bytes(buf)


async def restore_upload(request):
    if _bot.shutting_down:
        raise web.HTTPServiceUnavailable()
    if request.content_type != "multipart/form-data" or request.headers.get("Content-Encoding"):
        raise web.HTTPUnsupportedMediaType()
    if request.content_length is None or request.content_length > _MAX_BACKUP:
        raise APIError("Provide an upload of at most 8 MiB", 413)
    # aiohttp also applies the app-wide JSON limit to each multipart body part.
    reader = await request.clone(client_max_size=_MAX_BACKUP).multipart()
    fields = {}
    while part := await reader.next():
        if not hasattr(part, "filename"):
            raise APIError("Nested multipart uploads are not supported", 400)
        if part.name not in ("file", "mode", "dry_run", "confirm", "confirm_empty") or part.name in fields:
            raise APIError("Unexpected upload field")
        if part.name == "file":
            filename = (part.filename or "").lower()
            if not filename.endswith((".json", ".json.gz")):
                raise APIError("Choose a .json or .json.gz backup")
            raw_bytes = await _read_part_bounded(part, _MAX_BACKUP)
            fields["file"] = await asyncio.to_thread(_decode_backup, raw_bytes, filename)
            del raw_bytes
        else:
            fields[part.name] = (await _read_part_bounded(part, 64)).decode()
    mode = fields.get("mode", "merge")
    dry_run = fields.get("dry_run", "true")
    if "file" not in fields or mode not in ("merge", "replace") or dry_run not in ("true", "false"):
        raise APIError("Invalid backup options")
    if dry_run == "false" and fields.get("confirm") != "true":
        raise APIError("Confirm the restore first")
    bundle = fields["file"]
    if mode == "replace" and not bundle["queue_present"]:
        raise APIError("A backup without a queue list supports merge only.", 400)
    empty = mode == "replace" and not bundle["queue"]
    if empty and dry_run == "false" and fields.get("confirm_empty") != "true":
        raise APIError("Explicitly confirm removal of all idle jobs.", 400)
    from .intake import resolve_and_validate_public_http_url

    async def _check_entry_url(entry_obj):
        try:
            is_url = bool(entry_obj[2][4][0])
            raw_url = str(entry_obj[2][4][1] or "").strip() if is_url else ""
        except (TypeError, IndexError):
            return
        if not raw_url:
            return
        low_url = raw_url.lower()
        if low_url.startswith(("http:", "https:")):
            await resolve_and_validate_public_http_url(raw_url, fail_closed_on_dns_error=True)
        elif not low_url.startswith("magnet:"):
            raise APIError("Unsupported URL scheme in backup entry", 400)

    try:
        for _, entry, _ in bundle["queue"]:
            await _check_entry_url(entry)
        for row in (bundle.get("quarantine") or {}).values():
            rec = row.get("record") if isinstance(row, dict) else None
            if isinstance(rec, dict) and rec.get("job_entry"):
                await _check_entry_url(rec["job_entry"])
        for rec in (bundle.get("failed_jobs") or []):
            if isinstance(rec, dict) and rec.get("job_entry"):
                await _check_entry_url(rec["job_entry"])
        if dry_run == "true":
            preview = await backup_utils.preview_portable_backup(bundle, mode=mode)
            return {"ok": True, "dry_run": True, "mode": mode, "preview": preview, "empty_replace": empty}
        summary = await backup_utils.restore_portable_backup(bundle, mode=mode, confirm_empty=empty)
        return {"ok": True, "dry_run": False, "summary": summary}
    finally:
        fields.clear()
        from bot.utils.telemetry import reclaim_memory

        await asyncio.to_thread(reclaim_memory, "post_restore")


def _extract_entry_host(entry: Any, meta: Any) -> str:
    """Extract normalized lowercase hostname from a queue entry URL or metadata."""
    from urllib.parse import urlsplit

    urls: list[str] = []
    if isinstance(entry, (list, tuple)) and len(entry) >= 3:
        try:
            au = entry[2][4]
            if isinstance(au, (list, tuple)) and len(au) >= 2 and isinstance(au[1], str):
                urls.append(au[1])
        except (IndexError, TypeError):
            pass
    if isinstance(meta, dict):
        for field in ("yt_url", "source_url"):
            val = meta.get(field)
            if isinstance(val, str) and val.strip():
                urls.append(val)
    for raw in urls:
        if raw.lower().startswith(("http://", "https://")):
            try:
                host = (urlsplit(raw).hostname or "").strip().lower().rstrip(".")
                if host:
                    return host
            except ValueError:
                continue
    return ""


async def dedup_queue_now(*, save_fn=None) -> dict[str, Any]:
    """Prune duplicate pending queue entries on demand respecting protected_qids, force_dup, and queue_dedup_scope."""
    from bot import batch_lock, queue_lock
    from bot.utils.batch_utils import clean_batch
    from bot.utils.history_utils import history_records_for_dedup
    from bot.utils.queue_utils import (
        QueueSnapshot,
        bump_queue_version,
        get_protected_qids,
    )
    from bot.utils.ytdlp_utils import find_duplicate_queue_qids
    from bot.workers.downloaders.dl_helpers import reconcile_prefetch_with_queue
    from bot.workers.handlers import queue as queue_facade

    raw_scope = getattr(_bot, "queue_dedup_scope", "both")
    dedup_scope = str(raw_scope or "both").strip().lower()
    if dedup_scope not in ("both", "queue", "queue_only", "history", "history_only"):
        dedup_scope = "both"
    need_history = dedup_scope not in ("queue", "queue_only")
    hist = getattr(_bot, "encode_history", None)
    seen_ids = (
        hist.get("seen_unique_ids")
        if (need_history and isinstance(hist, dict) and isinstance(hist.get("seen_unique_ids"), dict))
        else {}
    )
    hist_records = history_records_for_dedup() if need_history else ()
    saver = save_fn if save_fn is not None else db_utils.save2db_queue_and_batches

    async with queue_lock, batch_lock:
        if not _bot.queue:
            return {"ok": True, "removed": 0, "revision": _bot.queue_version}
        protected = get_protected_qids(_bot.queue, include_slot_zero=not _bot.paused)
        dups = find_duplicate_queue_qids(
            _bot.queue,
            _bot.queue_meta,
            seen_ids,
            hist_records,
            protected_qids=protected,
            scope=dedup_scope,
        )
        if not dups:
            return {"ok": True, "removed": 0, "revision": _bot.queue_version}
        before = QueueSnapshot(deleting=True)
        for qid in dups:
            _bot.queue.pop(qid, None)
            _bot.queue_meta.pop(qid, None)
            await clean_batch(key=qid)
        bump_queue_version()
        if not await before.persist(saver, finalize_removals=False):
            raise web.HTTPServiceUnavailable()
        removed = before.record_removals()
        queue_facade._cleanup_cleared_job_state(dups)
        queue_facade.sync_active_queue_uids()
        await before.discard_removed_subtitles(removed)
        rev = _bot.queue_version
        q_snap = dict(_bot.queue)
    reconcile_prefetch_with_queue(q_snap)
    return {"ok": True, "removed": len(dups), "revision": rev}


def _parse_optional_mb_bound(data: dict[str, Any], key: str) -> int | None:
    if key not in data or data.get(key) is None or data.get(key) == "":
        return None
    raw = data.get(key)
    if isinstance(raw, bool):
        raise APIError(f"{key} must be a non-negative number", 400)
    num = _finite_float(raw)
    if num is None or num < 0:
        raise APIError(f"{key} must be a finite non-negative number", 400)
    return int(num * 1048576)


_delete_reviews: dict[str, tuple[float, tuple]] = {}
_preview_clock = time.monotonic


async def bulk_remove_queue(data: dict[str, Any], *, save_fn=None) -> dict[str, Any]:
    """Preview or atomically delete pending jobs matching host/contains/size filters."""
    from bot import batch_lock, queue_lock
    from bot.utils.batch_utils import clean_batch
    from bot.utils.queue_query import queue_item_size_bytes
    from bot.utils.queue_utils import (
        QueueSnapshot,
        bump_queue_version,
        get_protected_qids,
    )
    from bot.workers.downloaders.dl_helpers import reconcile_prefetch_with_queue
    from bot.workers.handlers import queue as queue_facade

    dry_run = data.get("dry_run")
    if not isinstance(dry_run, bool):
        raise APIError("dry_run must be a boolean", 400)

    raw_host = data.get("host")
    if raw_host is not None and not isinstance(raw_host, str):
        raise APIError("host must be a string", 400)
    target_host = (raw_host or "").strip().lower().rstrip(".")

    raw_contains = data.get("contains")
    if raw_contains is not None and not isinstance(raw_contains, str):
        raise APIError("contains must be a string", 400)
    target_contains = (raw_contains or "").strip().casefold()

    min_bytes = _parse_optional_mb_bound(data, "min_size_mb")
    max_bytes = _parse_optional_mb_bound(data, "max_size_mb")
    if min_bytes is not None and max_bytes is not None and min_bytes > max_bytes:
        raise APIError("min_size_mb cannot exceed max_size_mb", 400)

    if not target_host and not target_contains and min_bytes is None and max_bytes is None:
        raise APIError("Specify at least one filter criterion", 400)

    def _matches(entry: Any, meta: Any) -> bool:
        if target_host:
            h = _extract_entry_host(entry, meta)
            if not h or (h != target_host and not h.endswith("." + target_host)):
                return False
        if target_contains:
            name = str(entry[0]) if isinstance(entry, (list, tuple)) and entry else ""
            title = str(meta.get("yt_title") or "") if isinstance(meta, dict) else ""
            preset = str(meta.get("preset") or "") if isinstance(meta, dict) else ""
            haystack = f"{name} {title} {preset}".casefold()
            if target_contains not in haystack:
                return False
        if min_bytes is not None or max_bytes is not None:
            size_b = queue_item_size_bytes(meta if isinstance(meta, dict) else {})
            if size_b <= 0:
                return False
            if min_bytes is not None and size_b < min_bytes:
                return False
            if max_bytes is not None and size_b > max_bytes:
                return False
        return True

    filters = target_host, target_contains, min_bytes, max_bytes
    saver = save_fn if save_fn is not None else db_utils.save2db_queue_and_batches
    async with queue_lock, batch_lock:
        protected = get_protected_qids(_bot.queue, include_slot_zero=not _bot.paused)
        matched_keys = tuple(
            qid for qid, entry in _bot.queue.items()
            if qid not in protected and _matches(entry, _bot.queue_meta.get(qid))
        )
        rev = _bot.queue_version
        review = (filters, rev, matched_keys)
        now = _preview_clock()
        while _delete_reviews:
            oldest = next(iter(_delete_reviews))
            if _delete_reviews[oldest][0] > now:
                break
            del _delete_reviews[oldest]
        if dry_run:
            token = secrets.token_urlsafe(24)
            if len(_delete_reviews) >= 64:
                del _delete_reviews[next(iter(_delete_reviews))]
            _delete_reviews[token] = (now + 300, review)
            return {
                "ok": True,
                "dry_run": True,
                "matched_count": len(matched_keys),
                "sample_names": [
                    str(entry[0]) if isinstance(entry := _bot.queue[qid], (list, tuple)) and entry else str(qid)
                    for qid in matched_keys[:10]
                ],
                "revision": rev,
                "preview_token": token,
            }
        token = data.get("preview_token")
        record = _delete_reviews.pop(token, None) if isinstance(token, str) else None
        if (not record or record[1] != review or type(data.get("revision")) is not int
                or data["revision"] != rev):
            raise web.HTTPConflict()
        if not matched_keys:
            return {
                "ok": True,
                "dry_run": False,
                "removed": 0,
                "matched_count": 0,
                "revision": _bot.queue_version,
            }
        before = QueueSnapshot(deleting=True)
        for qid in matched_keys:
            _bot.queue.pop(qid, None)
            _bot.queue_meta.pop(qid, None)
            await clean_batch(key=qid)
        bump_queue_version()
        if not await before.persist(saver, finalize_removals=False):
            raise web.HTTPServiceUnavailable()
        removed = before.record_removals()
        queue_facade._cleanup_cleared_job_state(matched_keys)
        queue_facade.sync_active_queue_uids()
        await before.discard_removed_subtitles(removed)
        rev = _bot.queue_version
        q_snap = dict(_bot.queue)
    reconcile_prefetch_with_queue(q_snap)
    return {
        "ok": True,
        "dry_run": False,
        "removed": len(matched_keys),
        "matched_count": len(matched_keys),
        "revision": rev,
    }


async def pause_after_current_action(data: dict[str, Any]) -> dict[str, Any]:
    """Validate and toggle Pause After Current Job via shared startup.after helper."""
    from bot.startup.after import set_pause_after_current

    enabled = data.get("enabled")
    if not isinstance(enabled, bool):
        raise APIError("enabled must be a boolean", 400)
    return await set_pause_after_current(enabled)
