"""Select a frame before rendering overlays, without touching borrowed files."""

from bot.utils.file_io import file_io
import asyncio
import json
import math
import os
import re
import uuid
from pathlib import Path
from typing import Any

from PIL import Image, ImageStat

from bot.config import _bot

_EXCLUDED_CHAPTER_RE = re.compile(
    r"\b(op\d*|opening|ed\d*|ending|ncop\d*|nced\d*|intro|outro|credits|preview|next\s+episode|recap|sponsor)\b",
    re.IGNORECASE,
)


def _chapter_time(raw: Any) -> float | None:
    """A missing or non-finite clock is not a measured timestamp."""
    if isinstance(raw, bool):
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError, OverflowError):
        return None
    return value if math.isfinite(value) else None


def _parse_video_chapters(raw_chapters: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_chapters, list):
        return []

    chapters: list[dict[str, Any]] = []
    for ch in raw_chapters:
        if not isinstance(ch, dict):
            continue
        start = _chapter_time(ch.get("start_time"))
        end = _chapter_time(ch.get("end_time"))
        if start is None or end is None:
            continue
        if start < 0:
            start = 0.0
        if end < start:
            end = start
        tags = ch.get("tags") if isinstance(ch.get("tags"), dict) else {}
        title = str(tags.get("title") or ch.get("title") or "").strip()
        chapters.append({"start": round(start, 3), "end": round(end, 3), "title": title})
    chapters.sort(key=lambda item: item["start"])
    return chapters


async def extract_video_chapters(
    filepath: str,
    *,
    timeout: float = 10.0,
) -> list[dict[str, Any]]:
    """Extract sorted chapter dicts `{'start', 'end', 'title'}` via bounded ffprobe."""
    if not filepath or not await file_io(os.path.isfile, str(filepath)):
        return []
    # The unified media probe already requests -show_chapters for local
    # files. Reuse its raw chapter list (including a known empty list) only
    # for the exact current file identity. Keep the chapter-specific parser
    # and bounded standalone fallback for unprobed/incomplete profiles.
    try:
        from bot.utils.media_profile import cached_media_profile

        profile = await cached_media_profile(str(filepath))
        raw = profile.get("raw") if isinstance(profile, dict) else None
        if isinstance(raw, dict) and isinstance(raw.get("chapters"), list):
            return _parse_video_chapters(raw["chapters"])
    except Exception:
        pass
    proc = None
    try:
        proc = await asyncio.create_subprocess_exec(
            "ffprobe",
            "-v",
            "quiet",
            "-print_format",
            "json",
            "-show_chapters",
            str(filepath),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        stdout, _ = await asyncio.wait_for(
            proc.communicate(), timeout=max(1.0, float(timeout))
        )
        if proc.returncode != 0 or not stdout:
            return []
        payload = json.loads(stdout.decode("utf-8", errors="replace"))
    except BaseException as exc:
        if proc is not None and proc.returncode is None:
            try:
                proc.kill()
                await proc.communicate()
            except Exception:
                await proc.wait()
        if not isinstance(exc, Exception):
            raise
        return []

    return _parse_video_chapters(payload.get("chapters") if isinstance(payload, dict) else None)


def get_excluded_chapter_ranges(
    chapters: list[dict[str, Any]] | None,
    duration: float,
    *,
    start_time: float = 0.0,
) -> list[tuple[float, float]]:
    """Return merged `[start, end]` ranges for OP/ED/Intro/Outro/Credits/Preview/Recap/Sponsor chapters.

    Times are relative to the sampling window starting at `start_time`.
    Safety fallback: returns `[]` when no chapters exist, `duration <= 0`, or excluded chapters
    cover >= 85% of the video duration.
    """
    dur = _chapter_time(duration)
    offset = _chapter_time(start_time)
    if not chapters or dur is None or dur <= 0.0 or offset is None:
        return []

    raw_ranges: list[tuple[float, float]] = []
    for ch in chapters:
        if not isinstance(ch, dict):
            continue
        title = str(ch.get("title") or "").strip()
        if not title or not _EXCLUDED_CHAPTER_RE.search(title):
            continue
        start = _chapter_time(ch.get("start", ch.get("start_time")))
        end = _chapter_time(ch.get("end", ch.get("end_time")))
        if start is None or end is None:
            continue
        start = max(0.0, start - offset)
        end = min(dur, end - offset)
        if end > start:
            raw_ranges.append((start, end))

    if not raw_ranges:
        return []

    raw_ranges.sort()
    merged: list[tuple[float, float]] = [raw_ranges[0]]
    for start, end in raw_ranges[1:]:
        prev_s, prev_e = merged[-1]
        if start <= prev_e + 0.05:
            merged[-1] = (prev_s, max(prev_e, end))
        else:
            merged.append((start, end))

    excluded_total = sum(e - s for s, e in merged)
    if excluded_total >= dur * 0.85:
        return []
    return merged


def timestamp_in_excluded_chapters(
    timestamp: float, excluded_ranges: list[tuple[float, float]]
) -> bool:
    return any(start <= timestamp <= end for start, end in excluded_ranges)


def filter_timestamps_by_chapters(
    timestamps: list[float],
    duration: float,
    excluded_ranges: list[tuple[float, float]] | None,
    *,
    count: int | None = None,
) -> list[float]:
    """Filter or redistribute candidate timestamps so frames land outside excluded chapter ranges."""
    dur = float(duration or 0.0)
    if not timestamps or not excluded_ranges or dur <= 0.0:
        return list(timestamps)

    if not any(timestamp_in_excluded_chapters(float(t), excluded_ranges) for t in timestamps):
        return list(timestamps)

    # Build allowed intervals: [0, dur] \ excluded_ranges
    allowed: list[tuple[float, float]] = []
    cursor = 0.0
    for s, e in sorted(excluded_ranges):
        if s > cursor + 0.1:
            allowed.append((cursor, s))
        cursor = max(cursor, e)
    if dur > cursor + 0.1:
        allowed.append((cursor, dur))

    total_allowed = sum(e - s for s, e in allowed)
    if not allowed or total_allowed <= 0.2:
        return list(timestamps)

    target_n = max(1, int(count if count is not None else len(timestamps)))
    margin = 0.05 if total_allowed < 2.0 else 0.15
    step = total_allowed / (target_n + 1)

    picked: list[float] = []
    for idx in range(1, target_n + 1):
        offset = step * idx
        acc = 0.0
        chosen = allowed[-1][1] - margin
        for s, e in allowed:
            span = e - s
            if acc + span >= offset:
                local = s + (offset - acc)
                lo = s + min(margin, span * 0.25)
                hi = e - min(margin, span * 0.25)
                chosen = max(lo, min(hi, local))
                break
            acc += span
        picked.append(round(max(0.0, min(dur, chosen)), 3))

    return picked


def plan_chapter_safe_timestamps(
    timestamps: list[float], duration: float, excluded_ranges: list[tuple[float, float]]
) -> tuple[list[float], list[tuple[float, float]]]:
    """Return selected times and effective exclusions for follow-up seeks."""
    planned = filter_timestamps_by_chapters(timestamps, duration, excluded_ranges)
    # The filter deliberately falls back to original times if there is too
    # little usable footage. In that case retries should also be unrestricted.
    if any(timestamp_in_excluded_chapters(ts, excluded_ranges) for ts in planned):
        return planned, []
    return planned, excluded_ranges


def format_chapters_token(
    chapters: list[dict[str, Any]] | None,
    *,
    max_items: int = 8,
) -> str:
    """Format up to `max_items` chapters as compact `MM:SS Title` lines for `{chapters}`."""
    if not chapters:
        return ""
    lines: list[str] = []
    limit = max(1, int(max_items))
    for ch in chapters:
        if not isinstance(ch, dict):
            continue
        measured_start = _chapter_time(ch.get("start", ch.get("start_time")))
        if measured_start is None:
            continue
        start = max(0, round(measured_start))
        h = start // 3600
        m = (start % 3600) // 60
        sec = start % 60
        ts = f"{h:02d}:{m:02d}:{sec:02d}" if h > 0 else f"{m:02d}:{sec:02d}"
        title = str(ch.get("title") or "").strip() or f"Chapter {len(lines) + 1}"
        lines.append(f"{ts} {title}")
        if len(lines) >= limit:
            break
    return "\n".join(lines)


def luminance(path):
    try:
        with Image.open(path) as image, image.convert("L") as gray:
            return ImageStat.Stat(gray).mean[0]
    except (OSError, ValueError):
        return None


async def select_frame(extract, timestamp, duration, output):
    if not await extract(timestamp, output):
        return False, timestamp
    if not getattr(_bot, "smart_frame_avoid_black", True):
        return True, timestamp
    score = await asyncio.to_thread(luminance, output)
    selected = timestamp
    if score is not None and score >= 12:
        return True, selected
    previous = timestamp
    for delta in (3, 6):
        at = min(timestamp + delta, max(0, duration - 0.05))
        if at <= previous:
            break
        previous = at
        candidate = Path(output).with_name(f".candidate_{uuid.uuid4().hex}.jpg")
        try:
            if await extract(at, str(candidate)):
                mean = await asyncio.to_thread(luminance, candidate)
                if mean is not None and (score is None or mean > score):
                    await file_io(os.replace, candidate, output)
                    selected, score = at, mean
                    if score >= 12:
                        break
        finally:
            await file_io(candidate.unlink, missing_ok=True)
    if score is None:
        # Extract reported success, but no candidate was a readable image.
        # The caller owns this extraction destination, not any source media.
        await file_io(Path(output).unlink, missing_ok=True)
        return False, timestamp
    return True, selected
