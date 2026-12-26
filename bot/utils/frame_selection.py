"""Select a frame before rendering overlays, without touching borrowed files."""

import asyncio
import json
import math
import os
import re
import uuid
from pathlib import Path
from typing import Any

from bot.config import _bot
from bot.utils.file_io import file_io, temporary_directory


def _lazy_pil(name: str):
    if name in globals():
        return globals()[name]
    from PIL import Image, ImageStat

    mapping = {"Image": Image, "ImageStat": ImageStat}
    globals().update(mapping)
    return mapping[name]


def __getattr__(name: str):
    if name in ("Image", "ImageStat"):
        return _lazy_pil(name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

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


# Chapter-only fallback occasionally sees large chapter/tag payloads.
# Keep its JSON budget bounded independently of video duration and file size.
_CHAPTER_JSON_MAX = 2 * 1024 * 1024


async def _read_chapter_json(proc):
    buf = bytearray()
    while chunk := await proc.stdout.read(64 * 1024):
        if len(buf) + len(chunk) > _CHAPTER_JSON_MAX:
            raise ValueError("Chapter metadata exceeds the local probe budget")
        buf.extend(chunk)
    await proc.wait()
    return buf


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
        stdout = await asyncio.wait_for(
            _read_chapter_json(proc), timeout=max(1.0, float(timeout))
        )
        if proc.returncode != 0 or not stdout:
            return []
        payload = json.loads(stdout.decode("utf-8", errors="replace"))
    except BaseException as exc:
        if proc is not None:
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
            # Drain only after stopping an oversized/cancelled probe. Do
            # not return while its pipe or child process is still active.
            cleanup = asyncio.create_task(proc.communicate())
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                completion = asyncio.gather(cleanup, return_exceptions=True)
                while not completion.done():
                    try:
                        await asyncio.shield(completion)
                    except asyncio.CancelledError:
                        continue
                raise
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
    Image = _lazy_pil("Image")
    ImageStat = _lazy_pil("ImageStat")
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
    score = await file_io(luminance, output)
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
                mean = await file_io(luminance, candidate)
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


def _score_thumbnail_frame(path: str) -> float | None:
    """Score a candidate frame: reward sharpness + contrast, penalize black (<25) and white (>235)."""
    from PIL import ImageFilter

    Image = _lazy_pil("Image")
    ImageStat = _lazy_pil("ImageStat")
    try:
        with Image.open(path) as img, img.convert("L") as gray:
            gray_stat = ImageStat.Stat(gray)
            mean_lum = float(gray_stat.mean[0])
            contrast = float(gray_stat.stddev[0])
            # FIND_EDGES copies the unfiltered one-pixel border. Its
            # brightness is not measured detail and can make a uniformly
            # lit frame score above a sharp, low-contrast picture.
            edge_std = 0.0
            if gray.width > 2 and gray.height > 2:
                with gray.filter(ImageFilter.FIND_EDGES) as edges:
                    with edges.crop((1, 1, gray.width - 1, gray.height - 1)) as interior:
                        edge_std = float(ImageStat.Stat(interior).stddev[0])
    except (OSError, ValueError):
        return None
    if not (math.isfinite(mean_lum) and math.isfinite(contrast) and math.isfinite(edge_std)):
        return None
    raw_score = edge_std * 1.5 + contrast
    if mean_lum < 25.0 or mean_lum > 235.0:
        return raw_score * 0.02 - 100.0
    return raw_score


def _save_telegram_jpeg(src_path: str, out_thumb: str) -> str | None:
    """Save winning frame as Telegram-compatible JPEG (<=320px max side, <200 KiB), closing all handles."""
    import io

    Image = _lazy_pil("Image")
    max_bytes = 200 * 1024
    try:
        with Image.open(src_path) as img, img.convert("RGB") as rgb:
            rgb.thumbnail((320, 320), Image.Resampling.LANCZOS)
            payload: bytes | None = None
            for quality in (85, 75, 65, 50, 35):
                with io.BytesIO() as buf:
                    rgb.save(buf, format="JPEG", quality=quality, optimize=True)
                    data = buf.getvalue()
                if len(data) < max_bytes:
                    payload = data
                    break
            if payload is None:
                return None
        out_path = Path(out_thumb)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = out_path.with_name(f".{out_path.name}.{uuid.uuid4().hex[:8]}.tmp")
        try:
            tmp_path.write_bytes(payload)
            os.replace(tmp_path, out_path)
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise
        return str(out_path)
    except (OSError, ValueError):
        return None


def _pick_and_save_best_frame(candidates: list[str], out_thumb: str) -> str | None:
    best_path: str | None = None
    best_score: float | None = None
    for cand in candidates:
        score = _score_thumbnail_frame(cand)
        if score is None:
            continue
        if best_score is None or score > best_score:
            best_score = score
            best_path = cand
    if best_path is None:
        return None
    return _save_telegram_jpeg(best_path, out_thumb)


def _smart_thumbnail_timestamps(duration: float) -> list[float]:
    dur = _chapter_time(duration) or 0.0
    if dur < 5.0:
        return [round(max(0.0, dur * 0.5), 3)]
    return [round(dur * (0.15 + 0.70 * idx / 4.0), 3) for idx in range(5)]


async def select_smart_thumbnail(
    video_path: str,
    out_thumb: str,
    *,
    duration: float = 0.0,
) -> str | None:
    """Extract 5 frames across 15%-85% of duration (1 if <5s), score via Pillow, save <=320px JPEG <200 KiB.

    Returns `out_thumb` on success, or `None` on any error/timeout so upload falls back cleanly.
    """
    if not video_path or not out_thumb:
        return None
    if not await file_io(os.path.isfile, str(video_path)):
        return None

    try:
        dur = float(duration or 0.0)
    except (TypeError, ValueError, OverflowError):
        dur = 0.0
    if not math.isfinite(dur) or dur < 0:
        dur = 0.0

    from bot.utils.media_profile import (
        cached_media_profile,
        probe_media_profile,
        visual_track_seek_window,
    )
    from bot.utils.media_sampling import display_frame_scale
    from bot.utils.sample_utils import run_subprocess_exec

    # The container duration can include other streams that outlive the
    # primary picture. Reuse the bounded local probe, and sample the actual
    # picture interval, including a known delayed video start.
    video_start, sample_dur = 0.0, dur
    try:
        profile = await cached_media_profile(str(video_path))
        if profile is None:
            profile = await probe_media_profile(str(video_path), timeout=8.0)
        if profile:
            start, length = visual_track_seek_window(profile)
            if length > 0:
                video_start, sample_dur = start, length
    except (OSError, ValueError, RuntimeError, TimeoutError):
        pass

    if sample_dur <= 0:
        try:
            from bot.utils.os_utils import get_video_metadata

            probed_dur, _, _ = await get_video_metadata(str(video_path))
            sample_dur = float(probed_dur or 0.0)
        except Exception:
            sample_dur = 0.0
    if not math.isfinite(sample_dur) or sample_dur < 0:
        sample_dur = 0.0

    timestamps = [video_start + ts for ts in _smart_thumbnail_timestamps(sample_dur)]
    try:
        async with temporary_directory(prefix="smart-thumb-") as tmp_dir:
            extracted: list[str] = []
            for idx, ts in enumerate(timestamps):
                cand = os.path.join(tmp_dir, f"frame_{idx}.jpg")
                argv = [
                    "ffmpeg",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-nostdin",
                    "-y",
                    "-ss",
                    f"{ts:.3f}",
                    "-threads",
                    "1",
                    "-filter_threads",
                    "1",
                    "-i",
                    str(video_path),
                    "-map",
                    "0:V:0",
                    "-frames:v",
                    "1",
                    "-vf",
                    display_frame_scale(640, 640),
                    "-threads",
                    "1",
                    "-q:v",
                    "3",
                    cand,
                ]
                try:
                    rc, _, _ = await run_subprocess_exec(argv, timeout=15.0)
                except (TimeoutError, OSError, ValueError):
                    continue
                if rc == 0 and await file_io(os.path.isfile, cand):
                    extracted.append(cand)
            if not extracted:
                return None
            # The image worker must finish before either the temporary
            # directory or the upload caller cleans up its output.
            return await file_io(_pick_and_save_best_frame, extracted, str(out_thumb))
    except Exception:
        return None
