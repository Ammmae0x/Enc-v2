"""Finite analytics over the bounded encode ledger and retained failure snapshots."""

import math
import time
from collections import defaultdict
from statistics import fmean

from bot.config import _bot
from bot.utils.history_utils import parse_history_timestamp, res_bucket_for_height
from bot.utils.time_utils import get_display_tz

CATEGORIES = ("anime", "movie", "series", "general")


def number(value, default=0.0):
    # A legacy flag is not a measured duration, byte count, percentage or SSIM.
    if isinstance(value, bool):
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


def _summary(label, rows):
    good = [
        r
        for r in rows
        if r.get("status", "completed") in ("completed", "success")
        and r.get("success") is not False
        and not r.get("quarantined")
    ]
    speeds, scores, savings, saved_sizes = [], [], [], []
    for r in good:
        raw_elapsed = r.get("encode_seconds", r.get("encode_sec"))
        raw_duration = r.get("media_seconds", r.get("duration"))
        elapsed = number(raw_elapsed)
        duration = number(raw_duration)
        if not r.get("remuxed") and elapsed > 0 and duration > 0:
            # A rejected or non-finite ratio is missing evidence, not 0×.
            ratio = number(duration / elapsed, None)
            if ratio is not None and ratio > 0:
                speeds.append(ratio)
        ssim = number(r.get("ssim"), -1)
        if 0 <= ssim <= 1:
            scores.append(ssim)
        sizes = _measured_sizes(r)
        if sizes is not None:
            size, output = sizes
            saved = size - output
            saved_sizes.append(saved)
            pct = number(100 * saved / size, None)
        else:
            # Older rows may retain a real percentage without both sizes. It
            # contributes to the percentage average, never the measured bytes.
            pct = number(r.get("saved_pct"), None)
        if pct is not None and pct <= 100:
            savings.append(pct)
    savings_pct = fmean(savings) if savings else None
    speed = fmean(speeds) if speeds else 0
    quality = fmean(scores) if scores else None
    success = len(good) / len(rows)
    # Bound speed's contribution and discount unreliable presets. Unknown SSIM is neutral.
    efficiency = success * (
        0.5 * max(0, min(100, savings_pct if savings_pct is not None else 0))
        + 30 * (quality if quality is not None else 0.9)
        + 20 * speed / (1 + speed)
    )
    held = sum(
        bool(r.get("quarantined") or r.get("status") == "quarantined") for r in rows
    )
    return {
        "name": label,
        "jobs": len(rows),
        "completed": len(good),
        "avg_saved_pct": round(savings_pct, 2) if savings_pct is not None else None,
        "savings_samples": len(savings),
        "saved_gb": round(sum(saved_sizes) / 1e9, 6) if saved_sizes else None,
        "measured_size_jobs": len(saved_sizes),
        "avg_speed": round(speed, 3),
        "speed_samples": len(speeds),
        "avg_ssim": round(quality, 5) if quality is not None else None,
        "success_rate": round(success * 100, 2),
        "quarantine_rate": round(100 * held / len(rows), 2),
        "efficiency": round(efficiency, 3),
    }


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
    for item, status in failures:
        if isinstance(item, dict) and item.get("err_type") not in (
            "CANCELLED",
            "SHUTDOWN",
        ):
            meta = item.get("queue_meta")
            rows.append(
                {
                    **(meta if isinstance(meta, dict) else {}),
                    "timestamp": item.get("timestamp"),
                    "status": status,
                }
            )
    return [r for r in rows if isinstance(r, dict)]


def analytics(records=None, *, now=None):
    rows = (
        _records() if records is None else [r for r in records if isinstance(r, dict)]
    )
    now = time.time() if now is None else now
    category_rows = {category: [] for category in CATEGORIES}
    for row in rows:
        category_rows[_category(row)].append(row)
    categories = {}
    for category, group in category_rows.items():
        ranks = _rank(group)
        categories[category] = {
            "best_preset": ranks[0]["name"]
            if ranks and ranks[0]["completed"]
            else None,
            "presets": ranks,
        }
    daily = [
        {"timestamp": now - day * 86400, "jobs": 0, "saved_bytes": 0, "measured_size_jobs": 0}
        for day in range(30, 0, -1)
    ]
    timezone = get_display_tz()
    for r in rows:
        if (r.get("status", "completed") not in ("completed", "success")
                or r.get("success") is False or r.get("quarantined")):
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
            if (sizes := _measured_sizes(r)) is not None:
                day["saved_bytes"] += int(sizes[0] - sizes[1])
                day["measured_size_jobs"] += 1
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
        "presets": _rank(rows),
        "codecs": _rank(rows, "codec"),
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
