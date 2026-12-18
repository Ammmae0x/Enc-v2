"""Queue ordering, duplicate matching and read-only forecasts."""

import re
from datetime import datetime, timedelta
from pathlib import Path

from bot.utils.time_utils import get_display_tz


def clean(name):
    return " ".join(re.findall(r"\w+", Path(name).stem.casefold().replace("_", " ")))


def duplicate(name, duration, size, queue, meta, history):
    if (
        not isinstance(duration, (int, float))
        or not isinstance(size, (int, float))
        or min(duration, size) <= 0
    ):
        return False
    key = clean(name)

    def matches(title, d, b):
        return bool(
            key
            and d
            and b
            and abs(duration - d) <= 2
            and abs(size - b) <= b * 0.01
            and clean(title) == key
        )

    for qid, item in queue.items():
        row = meta.get(qid) or {}
        if matches(item[0], row.get("media_seconds"), row.get("size_bytes")):
            return True
    return any(
        matches(
            r.get("title") or r["name"], r.get("media_seconds"), r.get("input_bytes")
        )
        for r in history
        if r.get("name")
    )


def series(name):
    m = re.match(r"(.+?)\s+(?:s(\d+)\s*e|part|pt|ep|episode)\s*(\d+)\b", clean(name))
    return (m[1], int(m[2] or 0), int(m[3])) if m else None


def night(state):
    from bot.workers.auto.schedule import is_within_window, parse_window_spec

    return is_within_window(
        datetime.now(get_display_tz()), *parse_window_spec(state.night_window)
    )


def choose(items, state, *, claim=False):
    from bot.workers.handlers.queue import _get_item_priority

    if not items:
        return None, None
    meta = state.queue_meta
    priority = max(_get_item_priority(meta, k) for k, _ in items)
    lane = [x for x in items if _get_item_priority(meta, x[0]) == priority]
    grouping = getattr(state, "series_grouping_enabled", False)
    if grouping:
        groups = {}
        for k, v in lane:
            key = series(v[0])
            groups.setdefault(key[0] if key else (k,), []).append((key, k, v))
        # Only the earliest episode from each series may compete in size lanes.
        heads = [min(group, key=lambda t: t[0]) for group in groups.values()]
        heads.sort(key=lambda t: not (meta.get(t[1]) or {}).get("continue_series"))
        lane = [(k, v) for _, k, v in heads]

    def size(row):
        return (meta.get(row[0]) or {}).get("size_bytes") or float("inf")

    quick = getattr(state, "quick_wins_first", False)
    cap = getattr(state, "quick_wins_max_mb", 150) * 1024**2
    streak = getattr(state, "quick_streak", 0)
    if quick and not streak:
        streak = max(
            (int((meta.get(k) or {}).get("quick_streak", 0)) for k, _ in lane),
            default=0,
        )
    large = [x for x in lane if size(x) > cap]
    if quick and streak >= 3 and large:
        chosen = large[0]
    else:
        if getattr(state, "day_night_size_split", False):
            heavy = getattr(state, "day_night_heavy_mb", 1024) * 1024**2
            prefer = night(state)
            lane = [x for x in lane if (size(x) >= heavy) == prefer] or lane
        chosen = next((x for x in lane if quick and size(x) <= cap), lane[0])
    if claim and grouping:
        series_key = series(chosen[1][0])
        if series_key:
            group = groups[series_key[0]]
            for _, k, _ in group:
                if isinstance(meta.get(k), dict):
                    meta[k].pop("continue_series", None)
            if len(group) > 1:
                following = min(
                    (row for row in group if row[1] != chosen[0]), key=lambda t: t[0]
                )
                meta.setdefault(following[1], {})["continue_series"] = True
    if claim and quick:
        state.quick_streak = min(3, streak + 1) if size(chosen) <= cap else 0
        for k, _ in items:
            if isinstance(meta.get(k), dict):
                meta[k].pop("quick_streak", None)
        if state.quick_streak and large:
            meta.setdefault(large[0][0], {})["quick_streak"] = state.quick_streak
    return chosen


def daily_totals(records, daily=None, timestamp=None):
    tz = get_display_tz()
    now = (
        datetime.now(tz) if timestamp is None else datetime.fromtimestamp(timestamp, tz)
    )
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    if isinstance(daily, dict) and daily.get("midnight") == midnight:
        return dict(daily)
    today = [r for r in records if r.get("timestamp", 0) >= midnight]
    return {
        "midnight": midnight,
        "input_bytes": sum(r.get("input_bytes", 0) for r in today),
        "output_bytes": sum(r.get("output_bytes", 0) for r in today),
    }


def hud(records, daily=None):
    totals = daily_totals(records, daily)
    speeds = [
        r["media_seconds"] / r["encode_seconds"]
        for r in records
        if r.get("media_seconds") and r.get("encode_seconds") and not r.get("remuxed")
    ][-10:]
    total = totals["input_bytes"]
    saved = total - totals["output_bytes"]
    speed = f"{sum(speeds) / len(speeds):.2f}×" if speeds else "n/a"
    return f"Last 10 speed {speed} · Saved today {saved / 1e9:.2f} GB ({saved * 100 / max(1, total):.1f}%)"


def forecast(rows, records):
    if not rows:
        return "Queue is empty."

    def ratio(key, denom, default):
        valid = [r for r in records if r.get(key, 0) > 0 and r.get(denom, 0) > 0]
        return (
            sum(r[key] for r in valid) / sum(r[denom] for r in valid)
            if valid
            else default
        )

    source_rate = ratio("input_bytes", "media_seconds", 1e6)
    fallback = 0
    total = duration = 0
    for row in rows:
        size = row.get("size_bytes")
        d = row.get("media_seconds")
        if not size or not d:
            fallback += 1
        size = size or (d or 600) * source_rate
        total += size
        duration += d or size / source_rate
    out = total * ratio("output_bytes", "input_bytes", 0.5)
    seconds = (
        duration * ratio("encode_seconds", "media_seconds", 1)
        + total / ratio("input_bytes", "dl_seconds", 5e6)
        + out / ratio("output_bytes", "up_seconds", 3e6)
    )
    eta = datetime.now(get_display_tz()) + timedelta(seconds=min(seconds, 1e10))
    return (
        f"Estimated queue plan · {len(rows)} jobs\nDownload {total / 1e9:.2f} GB · Output {out / 1e9:.2f} GB\n"
        f"Saved {(total - out) / 1e9:.2f} GB · ETA {eta:%Y-%m-%d %H:%M %Z}\n"
        f"Incomplete metadata: {fallback} · {'historical estimates' if records else 'fallback estimates'}"
    )
