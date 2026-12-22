"""Finite analytics over the bounded encode ledger and retained failure snapshots."""

import math
import time
from collections import defaultdict
from statistics import fmean

from bot.config import _bot
from bot.utils.history_utils import res_bucket_for_height

CATEGORIES = ("anime", "movie", "series", "general")


def number(value, default=0.0):
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return result if math.isfinite(result) and abs(result) < 1e30 else default


def _category(record):
    value = str(record.get("category", "")).lower()
    return value if value in CATEGORIES else "general"


def _saved(record):
    return number(record.get("input_bytes")) - number(record.get("output_bytes"))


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
        elapsed = number(r.get("encode_seconds", r.get("encode_sec")))
        duration = number(r.get("media_seconds", r.get("duration")))
        if not r.get("remuxed") and elapsed > 0 and duration > 0:
            speeds.append(number(duration / elapsed))
        ssim = number(r.get("ssim"), -1)
        if 0 <= ssim <= 1:
            scores.append(ssim)
        size = number(r.get("input_bytes"))
        saved = size - number(r.get("output_bytes"))
        saved_sizes.append(saved)
        savings.append(
            number(100 * saved / size) if size > 0 else number(r.get("saved_pct"))
        )
    savings_pct = fmean(savings) if savings else 0
    speed = fmean(speeds) if speeds else 0
    quality = fmean(scores) if scores else None
    success = len(good) / len(rows)
    # Bound speed's contribution and discount unreliable presets. Unknown SSIM is neutral.
    efficiency = success * (
        0.5 * max(0, min(100, savings_pct))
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
        "avg_saved_pct": round(savings_pct, 2),
        "saved_gb": round(sum(saved_sizes) / 1e9, 6),
        "avg_speed": round(speed, 3),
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
        {"timestamp": now - day * 86400, "jobs": 0, "saved_bytes": 0}
        for day in range(30, 0, -1)
    ]
    for r in rows:
        age = now - number(r.get("timestamp"), -1e20)
        if (
            0 <= age < 30 * 86400
            and r.get("status", "completed") in ("completed", "success")
            and r.get("success") is not False
            and not r.get("quarantined")
        ):
            day = daily[-1 - int(age // 86400)]
            day["jobs"] += 1
            day["saved_bytes"] += int(_saved(r))
    trends = {}
    for days in (7, 30):
        series = daily[-days:]
        trends[f"{days}d"] = {
            "jobs": sum(d["jobs"] for d in series),
            "saved_bytes": sum(d["saved_bytes"] for d in series),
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
