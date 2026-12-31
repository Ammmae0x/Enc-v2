"""Queue ordering, duplicate matching and read-only forecasts."""

import heapq
import math
import re
from collections import deque
from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from bot.utils.time_utils import get_display_tz, project_finish_datetime_with_window


_MEDIA_SUFFIXES = frozenset({
    ".mkv", ".mp4", ".m4v", ".webm", ".mov", ".avi", ".ts", ".m2ts", ".mts",
    ".flv", ".f4v", ".wmv", ".asf", ".mpg", ".mpeg", ".m2v", ".3gp", ".3g2",
    ".ogm", ".ogv", ".vob", ".mxf", ".rm", ".rmvb", ".divx",
})


def clean(name):
    # History titles often have no container suffix. Path.stem would mistake
    # a dotted episode number (12.5) or year for an extension, causing both
    # false duplicate warnings and missed matches to the corresponding file.
    path = Path(name)
    title = path.stem if path.suffix.casefold() in _MEDIA_SUFFIXES else path.name
    return " ".join(re.findall(r"\w+", title.casefold().replace("_", " ")))


def _positive(value):
    if isinstance(value, bool):
        return 0.0
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return number if number > 0 and math.isfinite(number) else 0.0

def duplicate(name, duration, size, queue, meta, history, state=None):
    scope = getattr(state, "queue_dedup_scope", "both")
    tolerance = getattr(state, "queue_dedup_size_tol_pct", 1.0) / 100
    seconds = getattr(state, "queue_dedup_dur_tol_sec", 2)
    if not isinstance(duration, (int, float)) or not isinstance(size, (int, float)):
        return False
    duration, size = _positive(duration), _positive(size)
    if not duration or not size or not isinstance(name, str) or not name:
        return False
    key = clean(name)

    def matches(title, d, b):
        d, b = _positive(d), _positive(b)
        return bool(
            key and d and b and abs(duration - d) <= seconds
            and abs(size - b) <= b * tolerance and isinstance(title, str) and clean(title) == key
        )

    for qid, item in queue.items() if scope != "history_only" else ():
        row = meta.get(qid)
        if not isinstance(item, (list, tuple)) or not item or not isinstance(row, dict):
            continue
        if matches(item[0], row.get("media_seconds"), row.get("size_bytes")):
            return True
    return scope != "queue_only" and any(
        matches(
            r.get("title") or r.get("name"), r.get("media_seconds"), r.get("input_bytes")
        )
        for r in history
        if isinstance(r, dict)
    )


def series(name):
    raw = re.sub(r"\.(mkv|mp4|webm|avi|mov|m4v|ts)$", "", name, flags=re.IGNORECASE)
    m = re.match(
        r"(.+?)(?:[\s._-]+(?:s(\d+)[ ._-]*e|part|pt|ep|episode|vol(?:ume)?|cd|disc)[ ._-]*|#|\[|\s+-\s+)(\d{1,4}(?:[.٫]\d+)?)(?![^\W_])",
        raw,
        re.IGNORECASE,
    )
    if not m:
        return None
    title = " ".join(re.findall(r"[^\W_]+", m[1].casefold()))
    number = Decimal(m[3].replace("٫", "."))
    if (
        not title
        or number in (480, 720, 1080, 1440, 2160, 4320)
        or 2020 <= number < 2030
    ):
        return None
    return title, int(m[2] or 0), number


def night(state) -> bool | None:
    from bot.workers.auto.schedule import is_within_window, parse_window_spec

    try:
        window = parse_window_spec(getattr(state, "night_window", "01:00-08:00"))
    except ValueError:
        # A malformed deployment setting must not stop the queue scheduler.
        return None
    return is_within_window(datetime.now(get_display_tz()), *window)


def choose(items, state, *, claim=False, now=None):
    from bot.workers.handlers.queue import _get_item_priority

    if not items:
        return None, None
    meta = state.queue_meta
    from bot.utils.queue_scheduler import mode, priority as row_priority, rank as scheduling_rank
    policy = mode(state)
    grouping = getattr(state, "series_grouping_enabled", False)
    quick = getattr(state, "quick_wins_first", False)
    split = getattr(state, "day_night_size_split", False)
    if policy == "fifo" and not (grouping or quick or split):
        # With only priority ordering, no secondary lane or advisory marker
        # is needed. Retain the first job on ties without allocating a list
        # of every job in the highest-priority lane.
        chosen = None
        priority = None
        for item in items:
            rank = _get_item_priority(meta, item[0])
            if priority is None or rank > priority:
                chosen, priority = item, rank
        return chosen

    def row_meta(qid):
        value = meta.get(qid)
        return value if isinstance(value, dict) else {}

    if policy != "fifo" and not grouping:
        # With no series heads to reconcile, keep only the best candidate.
        # Priority still defines the lane, before the cost/age tie-breaker.
        # Strict comparisons retain the first item on equal ranks.
        import time
        now = time.time() if now is None else now
        chosen = priority = best_rank = None
        for item in items:
            row = row_meta(item[0])
            item_priority = row_priority(row)
            if priority is not None and item_priority < priority:
                continue
            item_rank = scheduling_rank(
                row, policy, now,
                best_rank=best_rank if item_priority == priority else None,
            )
            if priority is None or item_priority > priority or item_rank < best_rank:
                priority, best_rank, chosen = item_priority, item_rank, item
        return chosen if chosen is not None else (None, None)

    def mark(qid, key, value):
        # Do not overwrite an opaque legacy row merely to save an advisory
        # scheduling marker. Missing rows can safely receive a new map.
        row = meta.setdefault(qid, {})
        if not isinstance(row, dict):
            return False
        row[key] = value
        return True

    priority = None
    lane = []
    # Selection is non-yielding: normalize each eligible priority once while
    # retaining the original queue order among jobs in the highest lane.
    for item in items:
        rank = _get_item_priority(meta, item[0])
        if priority is None or rank > priority:
            priority, lane = rank, [item]
        elif rank == priority:
            lane.append(item)
    if policy != "fifo" and grouping:
        # Ranked policies only need each group's earliest eligible episode.
        # The FIFO path below still retains all members for continuation
        # marker updates. Keep first-seen group/episode order on ties.
        heads = {}
        for k, v in lane:
            key = series(v[0])
            group_id = key[0] if key else (k,)
            head = heads.get(group_id)
            if head is None or key < head[0]:
                heads[group_id] = (key, k, v)
        import time
        now = time.time() if now is None else now
        chosen = best_rank = None
        for _, k, v in heads.values():
            row = row_meta(k)
            rank = (
                scheduling_rank(
                    row, policy, now,
                    best_rank=best_rank[0] if best_rank is not None else None,
                ),
                not row.get("continue_series"),
            )
            if best_rank is None or rank < best_rank:
                chosen, best_rank = (k, v), rank
        return chosen if chosen is not None else (None, None)

    if grouping:
        groups = {}
        for k, v in lane:
            key = series(v[0])
            groups.setdefault(key[0] if key else (k,), []).append((key, k, v))
        # Only the earliest episode from each series may compete in size lanes.
        heads = [min(group, key=lambda t: t[0]) for group in groups.values()]
        heads.sort(key=lambda t: not row_meta(t[1]).get("continue_series"))
        lane = [(k, v) for _, k, v in heads]

    # The priority/series lane is already ordered. Size policy needs only
    # its first eligible candidates, not a size dict and two full sub-lists.
    cap = getattr(state, "quick_wins_max_mb", 150) * 1024**2
    fairness = getattr(state, "quick_wins_fairness_streak", 3)
    streak = int(_positive(getattr(state, "quick_streak", 0)))
    restore_streak = quick and not streak
    heavy = getattr(state, "day_night_heavy_mb", 1024) * 1024**2 if split else 0
    first_small = first_large = first_markable_large = None
    first_by_size = [None, None]
    small_by_size = [None, None]
    if quick or split:
        for item in lane:
            qid = item[0]
            row = row_meta(qid)
            measured = _positive(row.get("size_bytes")) or math.inf
            small = quick and measured <= cap
            if restore_streak:
                restored = int(_positive(row.get("quick_streak")))
                if restored > streak:
                    streak = restored
            if small and first_small is None:
                first_small = item
            if quick and measured > cap:
                if first_large is None:
                    first_large = item
                if claim and first_markable_large is None and (
                    qid not in meta or isinstance(meta[qid], dict)
                ):
                    first_markable_large = item
            if split:
                size_class = measured >= heavy
                if first_by_size[size_class] is None:
                    first_by_size[size_class] = item
                if small and small_by_size[size_class] is None:
                    small_by_size[size_class] = item

    chosen_small = False
    if quick and streak >= fairness and first_large is not None:
        chosen = first_large
    else:
        prefer = night(state) if split else None
        if prefer is not None and first_by_size[prefer] is not None:
            candidate_small = small_by_size[prefer]
            fallback = first_by_size[prefer]
        else:
            candidate_small = first_small
            fallback = lane[0]
        chosen_small = candidate_small is not None
        chosen = candidate_small if chosen_small else fallback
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
                mark(following[1], "continue_series", True)
    if claim and quick:
        state.quick_streak = min(fairness, streak + 1) if chosen_small else 0
        for k, _ in items:
            if isinstance(meta.get(k), dict):
                meta[k].pop("quick_streak", None)
        if state.quick_streak and first_markable_large is not None:
            mark(first_markable_large[0], "quick_streak", state.quick_streak)
    return chosen


def daily_totals(records, daily=None, timestamp=None):
    from bot.utils.history_utils import _reported_sizes, is_completed_history_record, parse_history_timestamp

    tz = get_display_tz()
    now = (
        datetime.now(tz) if timestamp is None else datetime.fromtimestamp(timestamp, tz)
    )
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    if isinstance(daily, dict) and daily.get("midnight") == midnight:
        return dict(daily)
    end = now.timestamp()
    jobs = total_in = total_out = 0
    for record in records:
        if not is_completed_history_record(record):
            continue
        stamp = parse_history_timestamp(record.get("timestamp"), tz=tz)
        if stamp is None or not midnight <= stamp <= end:
            continue
        size_in, size_out = _reported_sizes(record)
        jobs += 1
        total_in += size_in
        total_out += size_out
    return {
        "midnight": midnight,
        "jobs": jobs,
        "input_bytes": total_in,
        "output_bytes": total_out,
    }


def hud(records, daily=None):
    from bot.utils.history_utils import _coerce_nonneg_int, is_completed_history_record

    totals = daily_totals(records, daily)
    newest_first = isinstance(records, Sequence)
    recent = deque(maxlen=10)
    for r in reversed(records) if newest_first else records:
        if not is_completed_history_record(r) or r.get("remuxed"):
            continue
        media = _positive(r.get("media_seconds"))
        encoded = _positive(r.get("encode_seconds"))
        if media and encoded and (speed := _positive(media / encoded)):
            recent.append(speed)
            if newest_first and len(recent) == recent.maxlen:
                break
    if newest_first:
        # Keep the previous chronological summation order.
        recent.reverse()
    average = _positive(sum(recent) / len(recent)) if recent else 0.0
    total = _coerce_nonneg_int(totals.get("input_bytes"))
    saved = total - _coerce_nonneg_int(totals.get("output_bytes"))
    speed = f"{average:.2f}×" if average else "n/a"
    return f"Last 10 speed {speed} · Saved today {saved / 1e9:.2f} GB ({saved * 100 / max(1, total):.1f}%)"


def _forecast_rates(records):
    """Aggregate the five independent historical ratios in one pass.

    Each pair still admits exactly the same valid rows and preserves the
    chronological summation order. Shared values are parsed only once.
    """
    from bot.utils.history_utils import is_completed_history_record

    source_bytes = source_seconds = 0.0
    encode_seconds = encode_media = 0.0
    download_bytes = download_seconds = 0.0
    output_bytes = output_input = 0.0
    upload_bytes = upload_seconds = 0.0
    for record in records or ():
        if not is_completed_history_record(record):
            continue
        source = _positive(record.get("input_bytes"))
        media = _positive(record.get("media_seconds"))
        output = _positive(record.get("output_bytes"))
        download = _positive(record.get("dl_seconds"))
        upload = _positive(record.get("up_seconds"))
        if source and media:
            source_bytes += source
            source_seconds += media
        if media and not record.get("remuxed"):
            encoded = _positive(record.get("encode_seconds"))
            if encoded:
                encode_seconds += encoded
                encode_media += media
        if source and download:
            download_bytes += source
            download_seconds += download
        if source and output:
            output_bytes += output
            output_input += source
        if output and upload:
            upload_bytes += output
            upload_seconds += upload

    def rate(numerator, denominator):
        return _positive(numerator / denominator) if denominator else 0.0

    measured = (
        rate(source_bytes, source_seconds),
        rate(encode_seconds, encode_media),
        rate(download_bytes, download_seconds),
        rate(output_bytes, output_input),
        rate(upload_bytes, upload_seconds),
    )
    defaults = (1e6, 1.0, 5e6, 0.5, 3e6)
    rates = tuple(value or default for value, default in zip(measured, defaults, strict=True))
    return (*rates, any(measured))


def forecast(rows, records, state=None, detail=False):
    if not rows:
        return "Queue is empty."

    source_rate, encode, download_rate, output_ratio, upload_rate, uses_history = _forecast_rates(records)
    fallback = 0
    total = duration = 0
    tiers = [0, 0, 0]
    top = []
    unordered_top = False
    quick = getattr(state, "quick_wins_max_mb", 150)
    heavy = getattr(state, "day_night_heavy_mb", 1024)
    transfer = 1 / download_rate + output_ratio / upload_rate
    for row in rows:
        size = _positive(row.get("size_bytes"))
        d = _positive(row.get("media_seconds"))
        if not size or not d:
            fallback += 1
        size = size or (d or 600) * source_rate
        mb = size / 1024**2
        tiers[0 if mb <= quick else 2 if mb >= heavy else 1] += 1
        if detail:
            cost = (d or size / source_rate) * encode + size * transfer
            item = (cost, mb, str(row.get("name") or "Unknown")[:65])
            # Keep only five candidates in a min-heap, sorting once for display.
            # A non-orderable legacy NaN cost needs the original sort semantics.
            if not unordered_top and math.isnan(cost):
                top.sort(reverse=True)
                unordered_top = True
            if unordered_top:
                top.append(item)
                top = sorted(top, reverse=True)[:5]
            elif len(top) < 5:
                heapq.heappush(top, item)
            elif item > top[0]:
                heapq.heapreplace(top, item)
        total += size
        duration += d or size / source_rate
    out = total * output_ratio
    seconds = duration * encode + total / download_rate + out / upload_rate
    tz = get_display_tz()
    eta = project_finish_datetime_with_window(
        min(seconds, 1e10),
        now=datetime.now(tz),
        window_cfg=getattr(state, "encode_window", None),
    )
    eta_text = f"{eta:%Y-%m-%d %H:%M %Z}" if eta is not None else "N/A"
    text = (
        f"Estimated queue plan · {len(rows)} jobs\nDownload {total / 1e9:.2f} GB · Output {out / 1e9:.2f} GB\n"
        f"Saved {(total - out) / 1e9:.2f} GB · ETA {eta_text}\n"
        f"Incomplete metadata: {fallback} · {'historical estimates' if uses_history else 'fallback estimates'}"
    )

    text += f"\nQuick ≤{quick} MB · {tiers[0]} | Medium · {tiers[1]} | Heavy ≥{heavy} MB · {tiers[2]}"
    if state:
        text += "\n" + " · ".join(
            f"{label} {'ON' if getattr(state, key, False) else 'OFF'}"
            for label, key in (
                ("Quick-Wins", "quick_wins_first"),
                ("Day/Night Split", "day_night_size_split"),
                ("Series Grouping", "series_grouping_enabled"),
            )
        )
        is_night = night(state)
        window_status = "unavailable (invalid schedule)" if is_night is None else ("active" if is_night else "inactive")
        text += f"\nNight Window {window_status}"
    if top:
        text += "\nLongest estimates\n" + "\n".join(
            f"{n}. {name} · {mb:.0f} MB · {cost / 60:.1f} min"
            for n, (cost, mb, name) in enumerate(top if unordered_top else sorted(top, reverse=True), 1)
        )
    return text
