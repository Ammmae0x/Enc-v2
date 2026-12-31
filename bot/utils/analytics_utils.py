"""Finite analytics over the bounded encode ledger and retained failure snapshots."""

import math
import time
from array import array
from collections import Counter, defaultdict
from datetime import datetime
from itertools import chain
from statistics import fmean

from bot.config import _bot
from bot.utils.history_utils import parse_history_timestamp, res_bucket_for_height
from bot.utils.time_utils import get_display_tz

CATEGORIES = ("anime", "movie", "series", "general")


def number(value, default=0.0):
    # Missing values and legacy flags are not numeric measurements.
    if value is None or isinstance(value, bool):
        return default
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return result if math.isfinite(result) and abs(result) < 1e30 else default


def _category(record):
    value = str(record.get("category", "")).lower()
    return value if value in CATEGORIES else "general"


def _measured_sizes(record):
    """Only two positive recorded file sizes establish measured storage savings."""
    size_in = number(record.get("input_bytes"), None)
    size_out = number(record.get("output_bytes"), None)
    if size_in is None or size_out is None or size_in <= 0 or size_out <= 0:
        return None
    return size_in, size_out


def is_completed_record(record):
    """Legacy records without status are complete; explicit failure/hold is not."""
    return (isinstance(record, dict)
            and record.get("status", "completed") in ("completed", "success")
            and record.get("success") is not False and not record.get("quarantined"))


def _measure_row(record):
    """One finite projection shared by preset, codec, category and trend summaries."""
    held = bool(record.get("quarantined") or record.get("status") == "quarantined")
    good = is_completed_record(record)
    if not good:
        return False, held, None, None, None, None
    elapsed = number(record.get("encode_seconds", record.get("encode_sec")))
    duration = number(record.get("media_seconds", record.get("duration")))
    speed = None
    if not record.get("remuxed") and elapsed > 0 and duration > 0:
        ratio = number(duration / elapsed, None)
        if ratio is not None and ratio > 0:
            speed = ratio
    ssim = number(record.get("ssim"), -1)
    score = ssim if 0 <= ssim <= 1 else None
    sizes = _measured_sizes(record)
    saved = None
    if sizes is not None:
        size, output = sizes
        saved = size - output
        pct = number(100 * saved / size, None)
    else:
        pct = number(record.get("saved_pct"), None)
    return True, held, speed, score, (pct if pct is not None and pct <= 100 else None), saved


class _RankTally:
    __slots__ = ("jobs", "completed", "held", "speeds", "scores", "savings", "saved_sizes")

    def __init__(self):
        self.jobs = self.completed = self.held = 0
        self.speeds, self.scores, self.savings, self.saved_sizes = (array("d") for _ in range(4))

    def add(self, measured):
        good, held, speed, score, pct, saved = measured
        self.jobs += 1
        self.completed += good
        self.held += held
        if speed is not None:
            self.speeds.append(speed)
        if score is not None:
            self.scores.append(score)
        if pct is not None:
            self.savings.append(pct)
        if saved is not None:
            self.saved_sizes.append(saved)

    def summary(self, label):
        return _summarize_values(label, self.jobs, self.completed, self.held,
                                 self.speeds, self.scores, self.savings, self.saved_sizes)


def _summarize_values(label, jobs, completed, held, speeds, scores, savings, saved_sizes):
    savings_pct = fmean(savings) if savings else None
    speed = fmean(speeds) if speeds else 0
    quality = fmean(scores) if scores else None
    success = completed / jobs
    efficiency = success * (
        0.5 * max(0, min(100, savings_pct if savings_pct is not None else 0))
        + 30 * (quality if quality is not None else 0.9)
        + 20 * speed / (1 + speed)
    )
    return {
        "name": label,
        "jobs": jobs,
        "completed": completed,
        "avg_saved_pct": round(savings_pct, 2) if savings_pct is not None else None,
        "savings_samples": len(savings),
        "saved_gb": round(sum(saved_sizes) / 1e9, 6) if saved_sizes else None,
        "measured_size_jobs": len(saved_sizes),
        "avg_speed": round(speed, 3),
        "speed_samples": len(speeds),
        "avg_ssim": round(quality, 5) if quality is not None else None,
        "success_rate": round(success * 100, 2),
        "quarantine_rate": round(100 * held / jobs, 2),
        "efficiency": round(efficiency, 3),
    }


def _summary(label, rows):
    # Single-axis ranking remains cheap and does not retain arrays for other
    # axes. Lists are faster here because each grouped history row is visited once.
    completed = held = 0
    speeds, scores, savings, saved_sizes = [], [], [], []
    for row in rows:
        good, is_held, speed, score, pct, saved = _measure_row(row)
        completed += good
        held += is_held
        if speed is not None:
            speeds.append(speed)
        if score is not None:
            scores.append(score)
        if pct is not None:
            savings.append(pct)
        if saved is not None:
            saved_sizes.append(saved)
    return _summarize_values(label, len(rows), completed, held, speeds, scores, savings, saved_sizes)


def _sorted_tallies(groups):
    return sorted(
        (tally.summary(label) for label, tally in groups.items()),
        key=lambda v: (-v["efficiency"], -v["completed"], v["name"]),
    )


def _rank(rows, key="preset"):
    groups = defaultdict(list)
    for r in rows:
        groups[str(r.get(key) or "default")].append(r)
    return sorted(
        (_summary(k, v) for k, v in groups.items()),
        key=lambda v: (-v["efficiency"], -v["completed"], v["name"]),
    )


def rank_presets(records):
    """Rank supplied history without computing unrelated analytics."""
    return _rank(r for r in records if isinstance(r, dict))


def _records():
    rows = list((_bot.encode_history or {}).get("records") or [])
    failures = [(item, "failed") for item in (_bot.failed_jobs or [])]
    failures.extend(
        (item.get("record"), "quarantined")
        for item in (_bot.quarantine or {}).values()
        if isinstance(item, dict) and item.get("held")
    )
    missing = object()
    for item, status in failures:
        if isinstance(item, dict) and item.get("err_type") not in (
            "CANCELLED",
            "SHUTDOWN",
        ):
            meta = item.get("queue_meta")
            # Failed/held rows never contribute completed-job measurements.
            # Keep only the fields read by ranking and recommendation, not
            # the complete retry metadata (which can be much larger).
            projected = {
                key: value
                for key in (
                    "preset", "codec", "category", "quarantined", "remuxed",
                    "height", "is_hdr", "hdr_tonemap",
                )
                if (value := meta.get(key, missing)) is not missing
            } if isinstance(meta, dict) else {}
            projected.update(timestamp=item.get("timestamp"), status=status)
            rows.append(projected)
    return [r for r in rows if isinstance(r, dict)]


def analytics(records=None, *, now=None):
    rows = (
        _records() if records is None else [r for r in records if isinstance(r, dict)]
    )
    now = time.time() if now is None else now
    presets, codecs = defaultdict(_RankTally), defaultdict(_RankTally)
    category_groups = {category: defaultdict(_RankTally) for category in CATEGORIES}
    daily = [
        {"timestamp": now - day * 86400, "jobs": 0, "saved_bytes": 0, "measured_size_jobs": 0}
        for day in range(30, 0, -1)
    ]
    timezone = get_display_tz()
    for r in rows:
        measured = _measure_row(r)
        preset = str(r.get("preset") or "default")
        presets[preset].add(measured)
        codecs[str(r.get("codec") or "default")].add(measured)
        category_groups[_category(r)][preset].add(measured)
        if not measured[0]:
            continue
        timestamp = parse_history_timestamp(r.get("timestamp"), tz=timezone)
        if timestamp is None:
            continue
        age = now - timestamp
        if 0 <= age <= 30 * 86400:
            # The stats windows include the exact cutoff. Treat every bucket's
            # older edge as inclusive and put a shared boundary in the newer
            # bucket, so the last seven buckets match the 7-day stats window.
            day = daily[-1 - max(0, math.ceil(age / 86400) - 1)]
            day["jobs"] += 1
            if measured[5] is not None:
                day["saved_bytes"] += int(measured[5])
                day["measured_size_jobs"] += 1
    categories = {}
    for category, group in category_groups.items():
        ranks = _sorted_tallies(group)
        categories[category] = {
            "best_preset": ranks[0]["name"]
            if ranks and ranks[0]["completed"]
            else None,
            "presets": ranks,
        }
    trends = {}
    for days in (7, 30):
        series = daily[-days:]
        trends[f"{days}d"] = {
            "jobs": sum(d["jobs"] for d in series),
            "saved_bytes": sum(d["saved_bytes"] for d in series),
            "measured_size_jobs": sum(d["measured_size_jobs"] for d in series),
            "daily": series,
        }
    return {
        "presets": _sorted_tallies(presets),
        "codecs": _sorted_tallies(codecs),
        "categories": categories,
        "trends": trends,
    }


def recommend(category, height, hdr, available):
    bucket = res_bucket_for_height(height)
    rows = [
        r
        for r in _records()
        if _category(r) == category
        and not r.get("remuxed")
        and isinstance(r.get("preset"), str)
        and r["preset"] in available
        and (not r.get("height") or res_bucket_for_height(r["height"]) == bucket)
        and bool(r.get("is_hdr") or r.get("hdr_tonemap")) == hdr
    ]
    return next((r for r in _rank(rows) if r["completed"] >= 2), None)


def operations_analytics(days, *, history=None, failures=None, now=None):
    """Combine persisted daily totals with bounded retained detail projections."""
    from bot.utils.host_telemetry import normalize_host
    from bot.web.ops_history import daily_series
    from bot.workers.auto.transcode_retry import failure_playbook

    if days not in (7, 30, 90):
        raise ValueError("Invalid analytics window")
    if history is None:
        history = _bot.encode_history or {}
    if failures is None:
        failures = chain(
            _bot.failed_jobs or (),
            (held.get("record") for held in (_bot.quarantine or {}).values()
             if isinstance(held, dict) and held.get("held")),
        )
    records = history.get("records") or ()
    timezone = get_display_tz()
    now = now or datetime.now(timezone)
    daily = daily_series(
        records, history.get("daily"), daily_history=history.get("daily_history"), days=days, _now=now,
    )
    day_by_key = {row["date"]: dict(row, failed=0) for row in daily}
    end = now.timestamp()
    presets, codecs, hosts, errors = Counter(), Counter(), Counter(), Counter()
    ratios = 0.0
    ratio_count = 0
    covered = 0

    def count(tally, label):
        # Historic stores cap record retention. Limit label cardinality as
        # well so an imported ledger cannot grow large per-label structures.
        label = str(label or "Unknown")[:128]
        tally[label if label in tally or len(tally) < 256 else "Other"] += 1

    def in_window(row):
        ts = parse_history_timestamp(row.get("timestamp"), tz=timezone)
        if ts is None or ts > end:
            return None
        try:
            return day_by_key.get(datetime.fromtimestamp(ts, tz=now.tzinfo).date().isoformat())
        except (OSError, OverflowError, ValueError):
            return None

    def add_failure(row, day):
        day["failed"] += 1
        count(errors, failure_playbook(row)["recovery_category"])

    for row in records:
        if not isinstance(row, dict) or (day := in_window(row)) is None:
            continue
        if not is_completed_record(row):
            if row.get("status") in ("failed", "quarantined") or row.get("success") is False:
                add_failure(row, day)
            continue
        covered += 1
        count(presets, row.get("preset"))
        count(codecs, row.get("codec"))
        host = normalize_host(row.get("source_host"))
        if host != "unknown":
            count(hosts, host)
        sizes = _measured_sizes(row)
        if sizes and (ratio := number(sizes[0] / sizes[1], None)) is not None:
            ratio_count += 1
            ratios += ratio
    for row in failures:
        if (isinstance(row, dict) and row.get("err_type") not in ("CANCELLED", "SHUTDOWN")
                and (day := in_window(row)) is not None):
            add_failure(row, day)
            try:
                source = row["job_entry"][2][4][1]
            except (IndexError, KeyError, TypeError):
                continue
            if isinstance(source, str) and source.startswith(("http://", "https://")):
                host = normalize_host(source)
                if host != "unknown":
                    count(hosts, host)

    def top(tally):
        return [{"label": label, "count": n} for label, n in tally.most_common(10)]

    completed = sum(day["jobs"] for day in daily)
    return {
        "days": days,
        "completed": completed,
        "failed": sum(errors.values()),
        "jobs_per_day": round(completed / days, 1),
        "saved_gib": round(sum(day["saved_bytes"] for day in daily) / (1 << 30), 3),
        "compression_ratio": round(ratios / ratio_count, 2) if ratio_count else None,
        "ratio_samples": ratio_count,
        "detail_completed": covered,
        "daily": list(day_by_key.values()),
        "presets": top(presets),
        "codecs": top(codecs),
        "hosts": top(hosts),
        "failure_categories": top(errors),
    }


def estimate_preflight(meta, *, preset=None, records=(), days=(), ram_bytes=None, disk_bytes=None, disk_floor=0):
    """Estimate one job using only shallow, bounded history and known source data."""
    import re
    from statistics import median

    from bot.utils.target_size import parse_target_size_spec

    height = number(meta.get("height"))
    resolution = res_bucket_for_height(height)
    label = str(preset or meta.get("preset") or "").casefold()
    matches = [
        row for row in records[-128:] if isinstance(row, dict)
        and not row.get("remuxed") and not row.get("fallback")
        and res_bucket_for_height(row.get("height")) == resolution
        and str(row.get("preset") or "").casefold() == label
    ]
    rtfs = [
        number(row.get("encode_seconds")) / number(row.get("media_seconds"))
        for row in matches if number(row.get("media_seconds")) >= 5 and number(row.get("encode_seconds")) > 0.5
    ]
    ratios = [
        number(row.get("output_bytes")) / number(row.get("input_bytes"))
        for row in matches if number(row.get("input_bytes")) > 0 and number(row.get("output_bytes")) > 0
    ]
    measured = len(rtfs) >= 3
    media = number(meta.get("media_seconds"))
    size = max(0, number(meta.get("size_bytes")))
    daily_in = sum(max(0, number(row.get("input_bytes"))) for row in days[:14] if isinstance(row, dict))
    daily_out = sum(max(0, number(row.get("output_bytes"))) for row in days[:14] if isinstance(row, dict))
    ratio = median(ratios) if len(ratios) >= 3 else daily_out / daily_in if daily_in and daily_out else 0.75
    ratio = min(4.0, max(0.05, ratio))
    target = number(meta.get("target_size_bytes"))
    if target <= 0 and meta.get("target_size"):
        try:
            target = parse_target_size_spec(meta["target_size"])[0]
        except (ValueError, TypeError):
            pass
    rtf = median(rtfs) if measured else {"480p": 1.0, "720p": 1.8, "1080p": 2.8, "4k": 6.0}.get(resolution, 3.0)
    if not measured and re.search(r"av1|svt", label):
        rtf *= 1.5
    typical_bps = {"480p": 800_000, "720p": 1_300_000, "1080p": 2_200_000, "4k": 5_000_000}.get(resolution, 2_200_000)
    expected = target if target > 0 else size * ratio if size else max(0, media * typical_bps / 8)
    low, high = (round(expected * 0.7), round(expected * 1.35)) if expected else (None, None)
    if target > 0:
        low, high = round(target * 0.85), round(target * 1.1)
    ram_floor = (512 if height > 1200 or "av1" in label else 256) << 20
    disk_required = round(disk_floor + size + (high or 0))
    ready = None if ram_bytes is None or disk_bytes is None else (
        ram_bytes >= ram_floor and disk_bytes >= disk_required
    )
    return {
        "encode_seconds": round(max(1, media * min(rtf, 50))) if media > 0 else None,
        "output_bytes_min": low, "output_bytes_max": high,
        "calibration": "preset_history" if measured else "heuristic",
        "history_samples": len(rtfs), "ready": ready,
        "ram_available_bytes": ram_bytes, "ram_required_bytes": ram_floor,
        "disk_free_bytes": disk_bytes, "disk_required_bytes": disk_required,
    }


def queue_job_preflight(meta, preset=None):
    from bot.utils.disk_governor import headroom, minimum_free_gib
    from bot.utils.history_utils import preflight_history_snapshot
    from bot.utils.telemetry import read_container_memory

    records, days = preflight_history_snapshot()
    try:
        disk = headroom()
    except (OSError, KeyError):
        disk = {"free_bytes": None, "minimum_mb": round(minimum_free_gib() * 1024)}
    return estimate_preflight(
        meta, preset=preset, records=records, days=days,
        ram_bytes=read_container_memory(cache_ttl_s=1.0).get("available_bytes"), disk_bytes=disk["free_bytes"],
        disk_floor=disk["minimum_mb"] << 20,
    )
