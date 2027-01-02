"""FFmpeg/FFprobe utility engines for /sample, /crftest, /trim, and /split."""

from __future__ import annotations

from bot.utils.file_io import file_io, temporary_directory
from bot.utils.process_lifecycle import reap_child, spawn_child
import asyncio
import json
import math
import os
import re
import shlex
import shutil
import signal
import stat
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from bot import LOGS
from bot.utils.bot_utils import hbs
from bot.utils.os_utils import _parse_positive_float, sanitize_filename
from bot.utils.svt_rate_control import rewrite_svt_nested_crf, svt_nested_crf

DEFAULT_SAMPLE_FONT = "fonts/Imprima_Love.ttf"
DEFAULT_AUTO_SAMPLE_ARGS = "-res 480 -q 32 -preset superfast -fps 24"
_SAMPLE_PRESETS = frozenset(("ultrafast", "superfast", "veryfast", "faster", "fast", "medium", "slow", "slower", "veryslow"))

# Dedicated concurrency guard so /sample & /crftest never stall behind queued encodes
# and never overload CPU concurrently.
_MEDIA_TOOL_SEMAPHORE: tuple[asyncio.AbstractEventLoop | None, asyncio.Semaphore] | None = None


def get_media_tool_semaphore() -> asyncio.Semaphore:
    global _MEDIA_TOOL_SEMAPHORE
    try:
        cur_loop: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
    except RuntimeError:
        cur_loop = None
    if _MEDIA_TOOL_SEMAPHORE is None or _MEDIA_TOOL_SEMAPHORE[0] is not cur_loop:
        _MEDIA_TOOL_SEMAPHORE = (cur_loop, asyncio.Semaphore(1))
    return _MEDIA_TOOL_SEMAPHORE[1]


def is_http_url(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    low = value.strip().lower()
    return low.startswith("http://") or low.startswith("https://")


def format_hms(seconds: float) -> str:
    """Format non-negative seconds as HH:MM:SS."""
    total = max(0, int(round(seconds)))
    hours = total // 3600
    minutes = (total % 3600) // 60
    secs = total % 60
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def escape_ffmpeg_filter_value(value: str) -> str:
    """Escape characters that FFmpeg filtergraph option parsing treats specially."""
    s = str(value).replace("\\", "/")
    s = s.replace(":", r"\:")
    s = s.replace("'", r"\'")
    return s


def parse_time_to_seconds(expr: str) -> float:
    """Parse seconds (e.g. '90', '90.5') or clock time ('MM:SS', 'HH:MM:SS.ms')."""
    if expr is None:
        raise ValueError("Empty timestamp")
    raw = str(expr).strip()
    if not raw or raw.startswith("-"):
        raise ValueError(f"Invalid timestamp: {expr!r}")

    if ":" not in raw:
        val = float(raw)
        if not math.isfinite(val):
            raise ValueError(f"Invalid timestamp: {expr!r}")
        if val < 0.0:
            raise ValueError(f"Invalid negative timestamp: {expr!r}")
        return val

    parts = raw.split(":")
    if len(parts) not in (2, 3):
        raise ValueError(f"Invalid timestamp format: {expr!r}")
    nums = [float(p) for p in parts]
    if not all(math.isfinite(n) for n in nums):
        raise ValueError(f"Invalid timestamp: {expr!r}")
    if any(n < 0 for n in nums):
        raise ValueError(f"Negative time component in: {expr!r}")
    if len(nums) == 2:
        mins, secs = nums
        total = mins * 60.0 + secs
    else:
        hrs, mins, secs = nums
        total = hrs * 3600.0 + mins * 60.0 + secs
    if not math.isfinite(total):
        raise ValueError(f"Invalid timestamp: {expr!r}")
    return total


def _active_encode_count() -> int:
    try:
        from bot.workers.encoders.encode import _ACTIVE_ENCODERS
        return len(_ACTIVE_ENCODERS)
    except Exception:
        return 0


def _sample_ffmpeg_threads() -> int:
    """Return cgroup-aware FFmpeg thread count for sample/montage extraction."""
    if _active_encode_count() > 0:
        return 1
    try:
        from bot.utils.telemetry import read_container_vcpus

        vcpus = max(1, int(math.floor(float(read_container_vcpus() or 2.0))))
    except Exception:
        vcpus = 2
    return min(4, vcpus)


def _wrap_sample_ffmpeg_priority(argv: list[str]) -> list[str]:
    """Prefix sample FFmpeg argv with nice/ionice on POSIX."""
    try:
        from bot.workers.encoders.encode import (
            apply_ffmpeg_ionice_args,
            apply_ffmpeg_nice_args,
        )

        return apply_ffmpeg_ionice_args(apply_ffmpeg_nice_args(list(argv)))
    except Exception:
        return list(argv)


def _move_or_copy(src: str, dst: str) -> None:
    """Use zero-copy atomic rename inside work_dir when possible, falling back to shutil.copy2."""
    try:
        os.replace(src, dst)
    except OSError:
        shutil.copy2(src, dst)


def _subprocess_kwargs() -> dict[str, Any]:
    return {"start_new_session": True} if os.name != "nt" else {}


def _kill_proc_tree(proc: asyncio.subprocess.Process) -> None:
    if not proc or proc.returncode is not None:
        return
    try:
        if os.name != "nt" and hasattr(os, "getpgid") and hasattr(os, "killpg"):
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            return
    except Exception:
        pass
    try:
        proc.kill()
    except Exception:
        pass


async def run_subprocess_exec(
    argv: list[str],
    *,
    timeout: float = 300.0,
    max_stdout: int = 2_097_152,
    max_stderr: int = 65_536,
    graceful_stop_s: float = 0.0,
    cwd: str | None = None,
) -> tuple[int, str, str]:
    """Execute argv cleanly without a shell, returning (returncode, stdout, stderr)."""
    proc = await spawn_child(asyncio.create_subprocess_exec,
        *[str(a) for a in argv],
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        **_subprocess_kwargs(),
        **({"cwd": cwd} if cwd is not None else {}),
    )
    # Decode the retained byte buffers directly; joining chunks would create
    # a second full copy while both the chunks and decoded text are alive.
    stdout_buf = bytearray()
    stderr_buf = bytearray()

    async def _read_stdout():
        while True:
            chunk = await proc.stdout.read(8192)
            if not chunk:
                break
            if len(stdout_buf) < max_stdout:
                take = min(len(chunk), max_stdout - len(stdout_buf))
                stdout_buf.extend(chunk[:take])

    async def _read_stderr():
        while True:
            chunk = await proc.stderr.read(8192)
            if not chunk:
                break
            stderr_buf.extend(chunk)
            if max_stderr > 0 and len(stderr_buf) > max_stderr:
                del stderr_buf[: len(stderr_buf) - max_stderr]

    t_out = asyncio.create_task(_read_stdout())
    t_err = asyncio.create_task(_read_stderr())
    exit_task = asyncio.create_task(proc.wait())
    readers_and_exit = asyncio.gather(t_out, t_err, exit_task)
    waiter = asyncio.shield(readers_and_exit)
    try:
        await asyncio.wait_for(waiter, timeout=timeout)
    except BaseException:
        await reap_child(proc, grace=graceful_stop_s or 0.35, readers=(t_out, t_err, readers_and_exit), exit_task=exit_task)
        raise

    return (
        int(proc.returncode if proc.returncode is not None else -1),
        stdout_buf.decode("utf-8", errors="replace"),
        stderr_buf.decode("utf-8", errors="replace"),
    )


async def run_ffprobe_json(src: str, timeout: float = 30.0) -> dict[str, Any]:
    """Run ffprobe returning parsed JSON format, streams, and chapters metadata."""
    argv = ["ffprobe", "-hide_banner", "-loglevel", "error"]
    if is_http_url(src):
        argv.extend(["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5"])
    src_arg = str(src)
    if not is_http_url(src_arg) and src_arg.startswith("-"):
        src_arg = f"./{src_arg}"
    argv.extend([
        "-show_format",
        "-show_streams",
        "-show_chapters",
        "-print_format",
        "json",
        src_arg,
    ])
    rc, stdout_txt, stderr_txt = await run_subprocess_exec(argv, timeout=timeout)
    if rc != 0:
        raise RuntimeError(stderr_txt.strip() or f"ffprobe failed with exit code {rc}")
    return json.loads(stdout_txt or "{}")


async def probe_media_details(src: str, timeout: float = 30.0) -> dict[str, Any]:
    """Extract normalized video/audio/subtitle/chapter metadata from a file or URL.

    Local files reuse the unified `media_profile.probe_media_profile` LRU cache.
    """
    if not is_http_url(src) and await file_io(os.path.isfile, src):
        try:
            from bot.utils.media_profile import probe_media_profile

            prof = await probe_media_profile(src, timeout=timeout)
            if prof.get("streams") or prof.get("duration", 0.0) > 0:
                return prof
        except Exception:
            pass
    details = await run_ffprobe_json(src, timeout=timeout)
    fmt = details.get("format", {}) or {}
    streams = details.get("streams", []) or []
    chapters_raw = details.get("chapters", []) or []

    non_cover_streams = [
        s for s in streams
        if s.get("codec_type") != "video"
        or not (s.get("disposition") or {}).get("attached_pic")
    ]
    video_streams = [s for s in non_cover_streams if s.get("codec_type") == "video"]
    audio_streams = [s for s in streams if s.get("codec_type") == "audio"]
    subtitle_streams = [s for s in streams if s.get("codec_type") == "subtitle"]

    v0 = video_streams[0] if video_streams else None
    from bot.utils.media_profile import container_format_duration, stream_timeline_extent

    duration = container_format_duration(fmt)
    if duration <= 0 and v0:
        # Preserve the direct-source fallback's primary-video preference;
        # the explicit track start is part of its seekable timeline.
        duration = stream_timeline_extent(v0, fmt)
    if duration <= 0:
        for s in non_cover_streams:
            sd = stream_timeline_extent(s, fmt) if s.get("codec_type") in ("video", "audio") else _parse_positive_float(s.get("duration"))
            if sd > 0:
                duration = sd
                break

    width = int(_parse_positive_float(v0.get("width"))) if v0 else 0
    height = int(_parse_positive_float(v0.get("height"))) if v0 else 0

    size_bytes = int(_parse_positive_float(fmt.get("size")))
    if size_bytes <= 0 and not is_http_url(src) and await file_io(os.path.isfile, src):
        try:
            size_bytes = await file_io(os.path.getsize, src)
        except OSError:
            size_bytes = 0

    bitrate_bps = _parse_positive_float(fmt.get("bit_rate"))
    if bitrate_bps <= 0 and size_bytes > 0 and duration > 0:
        bitrate_bps = (size_bytes * 8.0) / duration

    chapters = []
    for idx, ch in enumerate(chapters_raw, start=1):
        start_s = _parse_positive_float(ch.get("start_time"))
        end_s = _parse_positive_float(ch.get("end_time"))
        if end_s <= start_s and duration > start_s:
            end_s = duration
        tags = ch.get("tags", {}) or {}
        title = str(tags.get("title") or f"Chapter {idx}").strip()
        chapters.append({"index": idx, "start": start_s, "end": end_s, "title": title})

    return {
        "duration": duration,
        "width": width,
        "height": height,
        "size_bytes": size_bytes,
        "bitrate_bps": bitrate_bps,
        "vcodec": (v0.get("codec_name") or "").lower() if v0 else None,
        "has_audio": bool(audio_streams),
        "format": fmt,
        "streams": streams,
        "video_streams": video_streams,
        "audio_streams": audio_streams,
        "subtitle_streams": subtitle_streams,
        "chapters": chapters,
        "raw": details,
    }


def _visual_sampling_interval(meta: dict[str, Any]) -> tuple[float, float]:
    from bot.utils.media_profile import visual_track_seek_window

    return visual_track_seek_window(meta)


def _strip_audio_for_estimate(src_streams: list[dict[str, Any]]) -> float:
    """Estimate total audio bitrate (bps) from source audio streams for full-size projection."""
    total_audio_bps = 0.0
    for st in src_streams:
        br = _parse_positive_float(st.get("bit_rate"))
        total_audio_bps += br if br > 0 else 128_000.0
    return total_audio_bps


# ---------------------------------------------------------------------------
# Feature A: /sample Montage Generator
# ---------------------------------------------------------------------------


@dataclass
class SampleOptions:
    total_duration: float = 60.0
    segments: int | None = None
    clip_duration: float | None = None
    trim_start_pct: float = 5.0
    trim_end_pct: float = 5.0
    crf: int = 26
    resolution: int = 720
    fast: bool = False
    mute: bool = False
    stamp: bool = True
    fade: bool = True
    auto_action: str | None = None
    auto_min_duration: int | None = None
    sync_timestamps: bool = False
    font_path: str = DEFAULT_SAMPLE_FONT
    video_preset: str = "veryfast"
    max_fps: int = 60


def _parse_trim_spec(raw: str) -> tuple[float, float]:
    parts = [p.strip() for p in str(raw).split(",") if p.strip()]
    if not parts or len(parts) > 2:
        raise ValueError(f"Invalid -trim value: {raw!r}")
    vals = [float(p) for p in parts]
    if len(vals) == 1:
        vals.append(vals[0])
    s_pct, e_pct = vals
    if not all(math.isfinite(v) for v in vals) or s_pct < 0 or e_pct < 0 or (s_pct + e_pct) >= 95.0:
        raise ValueError(f"Trim percentages out of range (0 <= start+end < 95): {raw!r}")
    return s_pct, e_pct


def _tokenize_cli(args_str: str) -> list[str]:
    if not args_str:
        return []
    try:
        return shlex.split(args_str)
    except ValueError:
        return str(args_str).split()


def parse_sample_args(args_str: str | None) -> tuple[SampleOptions, list[str]]:
    """Parse /sample CLI flags cleanly and return (SampleOptions, positional_tokens)."""
    opts = SampleOptions()
    tokens = _tokenize_cli(args_str or "")
    pos: list[str] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        low = tok.lower()

        def _next_val(flag: str) -> str:
            nonlocal i
            if i + 1 >= len(tokens):
                raise ValueError(f"Missing value after {flag}")
            i += 1
            return tokens[i]

        if low in ("-t", "--total"):
            val = float(_next_val(tok))
            if not math.isfinite(val) or val <= 0:
                raise ValueError("-t must be finite and > 0 seconds")
            opts.total_duration = min(300.0, max(5.0, val))
        elif low in ("-n", "--segments"):
            val = int(_next_val(tok))
            if val < 1 or val > 24:
                raise ValueError("-n must be between 1 and 24")
            opts.segments = val
        elif low in ("-c", "--clip"):
            val = float(_next_val(tok))
            if not math.isfinite(val) or not 1.0 <= val <= 60.0:
                raise ValueError("-c must be between 1 and 60 finite seconds")
            opts.clip_duration = val
        elif low in ("-trim", "--trim", "-skip"):
            opts.trim_start_pct, opts.trim_end_pct = _parse_trim_spec(_next_val(tok))
        elif low in ("-q", "--crf"):
            val = int(_next_val(tok))
            if val < 0 or val > 51:
                raise ValueError("-q CRF must be between 0 and 51")
            opts.crf = val
        elif low in ("-res", "--res"):
            raw_r = _next_val(tok).lower().rstrip("p")
            if raw_r in ("0", "orig", "native", "source"):
                opts.resolution = 0
            else:
                r_val = int(raw_r)
                if r_val < 144 or r_val > 2160:
                    raise ValueError(f"Unsupported -res height: {raw_r}")
                opts.resolution = r_val
        elif low in ("-preset", "--preset"):
            preset = _next_val(tok).strip().lower()
            if preset not in _SAMPLE_PRESETS:
                raise ValueError("Unsupported H.264 sample preset")
            opts.video_preset = preset
        elif low in ("-fps", "--fps"):
            fps = int(_next_val(tok))
            if not 1 <= fps <= 60:
                raise ValueError("-fps cap must be between 1 and 60")
            opts.max_fps = fps
        elif low in ("-fast", "--fast"):
            opts.fast = True
        elif low in ("-mute", "--mute"):
            opts.mute = True
        elif low in ("-stamp", "--stamp"):
            opts.stamp = True
        elif low in ("-nostamp", "--nostamp", "-no-stamp"):
            opts.stamp = False
        elif low in ("-nofade", "--nofade"):
            opts.fade = False
        elif low in ("-sync", "--sync"):
            opts.sync_timestamps = True
        elif low in ("-auto", "--auto"):
            mode = "status"
            if i + 1 < len(tokens):
                nxt_low = tokens[i + 1].lower()
                if nxt_low in ("on", "off", "enable", "disable", "status", "true", "false"):
                    i += 1
                    if nxt_low in ("on", "enable", "true"):
                        mode = "on"
                    elif nxt_low in ("off", "disable", "false"):
                        mode = "off"
                    else:
                        mode = "status"
                elif nxt_low in ("min", "mindur", "min_duration"):
                    if i + 2 >= len(tokens):
                        raise ValueError(f"Missing seconds after {tokens[i]} {tokens[i + 1]}")
                    raw_arg = tokens[i + 2].strip().lower()
                    if raw_arg in ("default", "reset"):
                        opts.auto_min_duration = -1
                    else:
                        try:
                            seconds = float(raw_arg.rstrip("s"))
                            if not math.isfinite(seconds):
                                raise ValueError("duration must be finite")
                            val = int(round(seconds))
                        except ValueError as exc:
                            raise ValueError(
                                f"Invalid duration for -auto min: {tokens[i + 2]!r}"
                            ) from exc
                        if val < 0 or val > 86400:
                            raise ValueError("-auto min seconds must be between 0 and 86400")
                        opts.auto_min_duration = val
                    mode = "min"
                    i += 2
            opts.auto_action = mode
        else:
            if tok.startswith("-") and not is_http_url(tok):
                raise ValueError(f"Unknown option: {tok}")
            pos.append(tok)
        i += 1

    return opts, pos


def get_effective_auto_sample_min_duration() -> int:
    """Return active minimum duration (seconds) required for post-encode AUTO_SAMPLE."""
    from bot.config import _bot, conf

    runtime_val = getattr(_bot, "auto_sample_min_duration", None)
    raw = runtime_val if runtime_val is not None else getattr(conf, "AUTO_SAMPLE_MIN_DURATION", 90)
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return 90


def compute_auto_sample_plan(
    duration: float | None,
    *,
    min_duration: float | None = None,
    trim_start_pct: float = 5.0,
    trim_end_pct: float = 5.0,
) -> tuple[int, float] | None:
    """Compute an adaptive `(num_clips, clip_sec)` auto-highlight plan for `duration`.

    Returns `None` if `duration` is missing, non-positive, or below `min_duration`.
    Never exceeds 25% of source duration or the usable trimmed window.
    """
    eff_min = float(min_duration) if min_duration is not None else float(get_effective_auto_sample_min_duration())
    if duration is None:
        return None
    try:
        dur = float(duration)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(dur) or dur <= 0 or dur < eff_min:
        return None

    if dur < 150.0:
        num_clips, clip_sec = 4, 5.0
    elif dur < 300.0:
        num_clips, clip_sec = 5, 5.0
    elif dur < 600.0:
        num_clips, clip_sec = 7, 6.0
    elif dur < 900.0:
        num_clips, clip_sec = 8, 5.5
    else:
        num_clips, clip_sec = 10, 6.0

    trim_frac = max(0.0, min(0.9, (float(trim_start_pct) + float(trim_end_pct)) / 100.0))
    usable_window = dur * (1.0 - trim_frac)
    if usable_window < min(dur, 2.0):
        usable_window = dur

    max_total = min(usable_window * 0.85, dur * 0.25)
    # Screenshot-synced highlights need at least one second per clip.
    if max_total < 1.0:
        return None

    if num_clips * clip_sec > max_total:
        scaled = max_total / num_clips
        if scaled >= 2.0:
            clip_sec = round(scaled, 2)
        else:
            num_clips = max(1, int(max_total // 2.0))
            clip_sec = round(max(1.0, min(clip_sec, max_total / num_clips)), 2)

    if num_clips * clip_sec >= usable_window:
        clip_sec = round(max(0.5, (usable_window * 0.85) / num_clips), 2)

    # Nearest-centisecond rounding can otherwise exceed the montage budget.
    if round(num_clips * clip_sec, 6) > max_total:
        clip_sec = math.floor((max_total / num_clips) * 100) / 100
    return int(num_clips), float(clip_sec)


def build_auto_sample_options(
    duration: float | None,
    args_str: str | None = None,
    *,
    min_duration: float | None = None,
) -> tuple[SampleOptions | None, tuple[int, float] | None]:
    """Build screenshot-synced SampleOptions using `compute_auto_sample_plan()`."""
    # Auto-generated highlights are lightweight previews, not another full
    # encode. User-supplied args follow the defaults so explicit options win.
    opts, _ = parse_sample_args(f"{DEFAULT_AUTO_SAMPLE_ARGS} {args_str or ''}")
    plan = compute_auto_sample_plan(
        duration,
        min_duration=min_duration,
        trim_start_pct=opts.trim_start_pct,
        trim_end_pct=opts.trim_end_pct,
    )
    if plan is None:
        return None, None
    num_clips, clip_sec = plan
    opts.segments = num_clips
    opts.clip_duration = clip_sec
    opts.total_duration = round(num_clips * clip_sec, 3)
    opts.sync_timestamps = True
    return opts, plan


def skip_known_short_auto_sample(profile: dict | None, args_str: str | None) -> bool:
    """Skip a RAM wait only when existing output metadata proves no sample is planned."""
    if not isinstance(profile, dict):
        return False
    try:
        reported_duration = float(profile.get("duration") or 0.0)
        if not math.isfinite(reported_duration) or reported_duration <= 0.0:
            return False
        duration = _visual_sampling_interval(profile)[1]
        minimum = get_effective_auto_sample_min_duration()
        if not math.isfinite(duration) or not (0.0 < duration < minimum):
            return False
        # Keep invalid options on the ordinary validation/error path.
        opts, plan = build_auto_sample_options(duration, args_str, min_duration=minimum)
        if opts is not None or plan is not None:
            return False
    except Exception:
        return False
    LOGS.info("[AutoSample] Skipped: duration %.1fs < min %ss", duration, minimum)
    return True


def format_auto_sample_caption(
    display_name: str | None,
    source_duration: float | None,
    num_clips: int,
    clip_sec: float,
    *,
    segments: list[tuple[float, float]] | None = None,
) -> str:
    """Format streamable highlight reel Telegram caption."""
    clip_lbl = (
        str(int(round(clip_sec)))
        if abs(clip_sec - round(clip_sec)) < 0.05
        else f"{clip_sec:.1f}"
    )
    approx_total = (
        int(round(sum(d for _, d in segments)))
        if segments
        else int(round(num_clips * clip_sec))
    )
    src_hms = format_hms(source_duration or 0.0)
    safe_name = sanitize_filename(display_name or "output")
    return (
        f"🎬 **Highlight Reel** ({num_clips} × {clip_lbl}s ≈ {approx_total}s) "
        f"| **Source:** `{src_hms}`\n`{safe_name}`"
    )


def compute_sample_segments(duration: float, opts: SampleOptions) -> list[tuple[float, float]]:
    """Compute non-overlapping (start_s, clip_dur_s) segments across trimmed video duration."""
    if duration <= 0:
        return []

    usable_start = duration * (opts.trim_start_pct / 100.0)
    usable_end = duration * (1.0 - opts.trim_end_pct / 100.0)
    usable_span = usable_end - usable_start
    if usable_span < min(duration, 2.0):
        usable_start = 0.0
        usable_end = duration
        usable_span = duration

    target_total = min(opts.total_duration, usable_span)

    if opts.segments is not None and opts.clip_duration is not None:
        n = opts.segments
        c = opts.clip_duration
    elif opts.segments is not None:
        n = opts.segments
        c = target_total / n
    elif opts.clip_duration is not None:
        c = opts.clip_duration
        n = max(1, int(round(target_total / c)))
    else:
        n = 6
        c = target_total / n

    c = max(1.0 if opts.sync_timestamps else 1.5, c)
    if n * c > usable_span:
        if usable_span / n >= 2.0:
            c = usable_span / n
        else:
            n = max(1, int(usable_span // 2.0))
            c = min(c, usable_span / n)

    if opts.sync_timestamps:
        from bot.utils.screenshot_utils import calculate_screenshot_timestamps

        centers = calculate_screenshot_timestamps(duration, count=n)
        if centers:
            if len(centers) * c > usable_span:
                c = max(0.5, min(c, usable_span / len(centers)))
            segments: list[tuple[float, float]] = []
            prev_end = usable_start
            upper_lim = min(usable_end, duration)
            total_centers = len(centers)
            for idx, center in enumerate(centers):
                remaining_after = (total_centers - 1 - idx) * c
                max_start = upper_lim - c - remaining_after
                desired = center - (c / 2.0)
                t = max(prev_end, min(max_start, desired))
                t = max(0.0, t)
                clip_len = min(c, max(0.0, upper_lim - t))
                t_round = round(t, 3)
                clip_round = round(clip_len, 3)
                if clip_round >= 0.5:
                    segments.append((t_round, clip_round))
                    prev_end = round(t_round + clip_round, 3)
            if segments:
                return segments

    if n == 1:
        start = max(usable_start, min(usable_end - c, usable_start + (usable_span - c) / 2.0))
        return [(round(max(0.0, start), 3), round(min(c, duration - max(0.0, start)), 3))]

    span_for_starts = max(0.0, usable_span - c)
    segments = []
    prev_end = usable_start
    for idx in range(n):
        frac = (idx + 0.5) / n
        desired = usable_start + frac * span_for_starts
        # Leave a full clip for every later segment inside the trimmed range.
        latest_start = usable_end - (n - idx) * c
        start = max(prev_end, min(latest_start, desired))
        end = min(usable_end, start + c)
        start_round = round(start, 3)
        clip_round = round(round(end, 3) - start_round, 3)
        if clip_round >= 0.5:
            segments.append((start_round, clip_round))
            prev_end = end
    if not segments and duration > 0:
        return [(0.0, round(min(duration, c), 3))]
    return segments


def build_drawtext_filter(
    timestamp_s: float,
    target_height: int = 720,
    font_path: str = DEFAULT_SAMPLE_FONT,
) -> str | None:
    """Build an FFmpeg drawtext filter string showing the source HH:MM:SS timestamp badge."""
    if not font_path or not os.path.isfile(font_path):
        return None
    escaped_font = escape_ffmpeg_filter_value(font_path)
    ts_text = format_hms(timestamp_s).replace(":", r"\:")
    base_h = target_height if target_height and target_height > 0 else 720
    font_size = max(18, min(42, int(base_h * 0.042)))
    return (
        f"drawtext=fontfile='{escaped_font}':text='{ts_text}':"
        f"fontcolor=white:fontsize={font_size}:box=1:boxcolor=black@0.6:"
        f"boxborderw=8:x=w-tw-16:y=h-th-16"
    )


def is_drawtext_error(stderr_text: str) -> bool:
    """Return True when FFmpeg failed due to drawtext filter or font errors."""
    if not stderr_text:
        return False
    low = stderr_text.lower()
    return any(
        kw in low
        for kw in (
            "no such filter: 'drawtext'",
            "filter 'drawtext'",
            "drawtext",
            "fontconfig",
            "cannot find a valid font",
            "cannot open resource",
            "freetype",
        )
    )


def build_sample_segment_args(
    src: str,
    start_s: float,
    clip_dur: float,
    seg_out: str,
    opts: SampleOptions,
    *,
    has_audio: bool,
    src_height: int = 720,
    source_fps: float = 0,
    allow_drawtext: bool = True,
    threads: int | None = None,
    faststart: bool = True,
) -> list[str]:
    """Build FFmpeg exec argv for extracting/encoding a single sample segment."""
    argv: list[str] = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y"]
    if is_http_url(src):
        argv.extend(["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5"])
    # FFmpeg applies per-file thread flags to the next input/output.
    # Bound both the input decoder and the filter graph, not just x264.
    eff_in_t = threads if (threads and threads > 0) else 1
    if not opts.fast:
        argv.extend(["-threads", str(eff_in_t), "-filter_threads", str(eff_in_t)])
    argv.extend(["-ss", f"{start_s:.3f}", "-i", str(src), "-t", f"{clip_dur:.3f}"])
    if threads and threads > 0:
        argv.extend(["-threads", str(threads)])

    argv.extend(["-map", "0:V:0"])
    if has_audio and not opts.mute:
        argv.extend(["-map", "0:a:0?"])

    if opts.fast:
        argv.extend(["-sn", "-c", "copy", "-avoid_negative_ts", "make_zero"])
        if opts.mute or not has_audio:
            argv.append("-an")
        argv.append(str(seg_out))
        return argv

    vf_parts: list[str] = []
    # A preview cap should reduce work before resizing and drawing text; retain
    # the source rate for slower clips and the unchanged ordinary /sample path.
    if opts.max_fps < 60 and source_fps > opts.max_fps:
        vf_parts.append(f"fps={opts.max_fps}")
    if opts.resolution and opts.resolution > 0:
        vf_parts.append(f"scale=-2:'trunc(min(ih,{opts.resolution})/2)*2'")
    else:
        vf_parts.append("scale=trunc(iw/2)*2:trunc(ih/2)*2")
    if opts.stamp and allow_drawtext:
        eff_h = min(src_height, opts.resolution) if (src_height and opts.resolution) else (opts.resolution or src_height or 720)
        dt_filter = build_drawtext_filter(start_s, target_height=eff_h, font_path=opts.font_path)
        if dt_filter:
            vf_parts.append(dt_filter)

    if vf_parts:
        argv.extend(["-vf", ",".join(vf_parts)])

    argv.extend([
        "-pix_fmt", "yuv420p",
        "-c:v", "libx264",
        "-preset", opts.video_preset,
        "-crf", str(opts.crf),
        "-fps_mode", "cfr",
        "-fpsmax", str(opts.max_fps),
        "-rc-lookahead", "10",
        "-x264-params", f"threads={eff_in_t}:lookahead-threads=1:rc-lookahead=10",
    ])

    if has_audio and not opts.mute:
        argv.extend(["-c:a", "aac", "-b:a", "96k", "-ac", "2", "-ar", "48000"])
        if opts.fade and clip_dur >= 0.8:
            fade_d = min(0.25, clip_dur / 4.0)
            fade_out_st = max(0.0, clip_dur - fade_d)
            argv.extend(["-af", f"afade=t=in:st=0:d={fade_d:.3f},afade=t=out:st={fade_out_st:.3f}:d={fade_d:.3f}"])
    else:
        argv.append("-an")

    if faststart:
        argv.extend(["-movflags", "+faststart"])
    argv.append(str(seg_out))
    return argv


def build_concat_args(list_file: str, out_path: str) -> list[str]:
    argv = [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
        "-f", "concat", "-safe", "0", "-i", str(list_file),
        "-c", "copy",
    ]
    if str(out_path).lower().endswith(".mp4"):
        argv.extend(["-movflags", "+faststart"])
    argv.append(str(out_path))
    return argv


def _sample_artifact_ready(path: str) -> bool:
    """Validate a completed artifact's type and nonempty size in one stat."""
    try:
        st = os.stat(path)
        return stat.S_ISREG(st.st_mode) and st.st_size > 0
    except OSError:
        return False


async def _release_sample_scratch(seg_paths: list[str], list_file: str | None = None) -> None:
    """Release this run's temporary clips only after final packaging succeeds."""
    for scratch in (*seg_paths, *((list_file,) if list_file else ())):
        try:
            await file_io(Path(scratch).unlink, missing_ok=True)
        except OSError as exc:
            LOGS.debug("[sample_utils] Failed to release sample scratch: %s", exc)


async def generate_sample_montage(
    src: str,
    work_dir: str,
    opts: SampleOptions,
    *,
    output_name: str | None = None,
    on_status: Callable[[str], Any] | None = None,
    prefetched_meta: dict[str, Any] | None = None,
) -> tuple[str, list[tuple[float, float]], bool]:
    """Generate a highlight montage MP4 from `src` inside isolated `work_dir`.

    Returns `(out_path, segments, drawtext_fallback_used)`.
    """
    await file_io(os.makedirs, work_dir, exist_ok=True)
    async with get_media_tool_semaphore():
        meta = prefetched_meta if prefetched_meta is not None else await probe_media_details(src)
        video_start, duration = _visual_sampling_interval(meta)
        if duration <= 0:
            raise ValueError("Could not determine video duration for sample generation.")

        segments = [(video_start + seek, length) for seek, length in compute_sample_segments(duration, opts)]
        if not segments:
            raise ValueError("No valid timestamps could be calculated for this video.")

        has_audio = bool(meta["has_audio"])
        src_height = int(meta["height"] or 720)
        source_fps = _parse_positive_float(meta.get("fps"))
        threads = _sample_ffmpeg_threads()

        allow_drawtext = bool(opts.stamp and opts.font_path and await file_io(os.path.isfile, opts.font_path) and not opts.fast)
        drawtext_fallback_used = bool(opts.stamp and not opts.fast and not allow_drawtext)

        seg_paths: list[str] = []
        seg_ext = ".mkv" if opts.fast else ".mp4"
        total_segs = len(segments)
        for idx, (st_s, dur_s) in enumerate(segments):
            if on_status:
                await on_status(f"✂️ Extracting highlight clip `{idx + 1}/{total_segs}` (`@{format_hms(st_s)}`)…")
            seg_path = os.path.join(work_dir, f"seg_{idx:03d}{seg_ext}")
            argv = build_sample_segment_args(
                src,
                st_s,
                dur_s,
                seg_path,
                opts,
                has_audio=has_audio,
                src_height=src_height,
                source_fps=source_fps,
                allow_drawtext=allow_drawtext,
                threads=threads,
                # Multi-clip samples are private intermediates. The final
                # concat alone needs a browser-ready moov atom at the front.
                faststart=total_segs == 1,
            )
            rc, _, err_txt = await run_subprocess_exec(_wrap_sample_ffmpeg_priority(argv), timeout=180.0)
            segment_ok = rc == 0 and await file_io(_sample_artifact_ready, seg_path)
            if not segment_ok and allow_drawtext and is_drawtext_error(err_txt):
                LOGS.warning("[sample_utils] drawtext failed at runtime; retrying segment without overlay: %s", err_txt.strip())
                allow_drawtext = False
                drawtext_fallback_used = True
                argv_retry = build_sample_segment_args(
                    src,
                    st_s,
                    dur_s,
                    seg_path,
                    opts,
                    has_audio=has_audio,
                    src_height=src_height,
                    source_fps=source_fps,
                    allow_drawtext=False,
                    threads=threads,
                    faststart=total_segs == 1,
                )
                rc, _, err_txt = await run_subprocess_exec(_wrap_sample_ffmpeg_priority(argv_retry), timeout=180.0)
                segment_ok = rc == 0 and await file_io(_sample_artifact_ready, seg_path)

            if not segment_ok:
                raise RuntimeError(f"Sample segment {idx + 1} failed: {err_txt.strip() or f'exit {rc}'}")
            seg_paths.append(seg_path)

        base_name = sanitize_filename(output_name or Path(str(src).split("?")[0]).stem or "sample")
        stem = Path(base_name).stem or "sample"
        out_path = os.path.join(work_dir, f"{stem}_sample.mp4")

        if not opts.fast:
            if len(seg_paths) == 1:
                await file_io(_move_or_copy, seg_paths[0], out_path)
                return out_path, segments, drawtext_fallback_used

            list_file = os.path.join(work_dir, "concat.txt")
            lines = [
                f"file '{os.path.abspath(sp).replace(chr(39), chr(39) + chr(92) + chr(39) + chr(39))}'"
                for sp in seg_paths
            ]
            await file_io(Path(list_file).write_text, "\n".join(lines) + "\n", encoding="utf-8")

            if on_status:
                await on_status("🎞 Stitching highlight clips into streaming MP4…")
            concat_argv = build_concat_args(list_file, out_path)
            rc, _, err_txt = await run_subprocess_exec(_wrap_sample_ffmpeg_priority(concat_argv), timeout=180.0)
            if rc != 0 or not await file_io(_sample_artifact_ready, out_path):
                raise RuntimeError(f"Sample concat failed: {err_txt.strip() or f'exit {rc}'}")
            # The final MP4 is now complete. Release this run's scratch clips
            # before the potentially long upload, without touching its source.
            await _release_sample_scratch(seg_paths, list_file)
            return out_path, segments, drawtext_fallback_used

        # Fast mode uses MKV intermediate slices so MKV-only codecs never crash;
        # attempt MP4 faststart remux/concat first, falling back cleanly to AAC audio or MKV.
        out_mkv = os.path.join(work_dir, f"{stem}_sample.mkv")
        if len(seg_paths) == 1:
            if on_status:
                await on_status("🎞 Packaging fast highlight clip…")
            remux_copy = [
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                "-i", seg_paths[0], "-map", "0:V:0",
            ]
            if has_audio and not opts.mute:
                remux_copy.extend(["-map", "0:a:0?", "-c", "copy"])
            else:
                remux_copy.extend(["-an", "-c:v", "copy"])
            remux_copy.extend(["-movflags", "+faststart", out_path])
            rc, _, _ = await run_subprocess_exec(remux_copy, timeout=120.0)
            if rc == 0 and await file_io(_sample_artifact_ready, out_path):
                await _release_sample_scratch(seg_paths)
                return out_path, segments, drawtext_fallback_used
            if has_audio and not opts.mute:
                remux_aac = [
                    "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                    "-i", seg_paths[0], "-map", "0:V:0", "-map", "0:a:0?",
                    "-c:v", "copy", "-c:a", "aac", "-b:a", "128k",
                    "-movflags", "+faststart", out_path,
                ]
                rc, _, _ = await run_subprocess_exec(remux_aac, timeout=120.0)
                if rc == 0 and await file_io(_sample_artifact_ready, out_path):
                    await _release_sample_scratch(seg_paths)
                    return out_path, segments, drawtext_fallback_used
            await file_io(_move_or_copy, seg_paths[0], out_mkv)
            await _release_sample_scratch(seg_paths)
            return out_mkv, segments, drawtext_fallback_used

        list_file = os.path.join(work_dir, "concat.txt")
        lines = [
            f"file '{os.path.abspath(sp).replace(chr(39), chr(39) + chr(92) + chr(39) + chr(39))}'"
            for sp in seg_paths
        ]
        await file_io(Path(list_file).write_text, "\n".join(lines) + "\n", encoding="utf-8")

        if on_status:
            await on_status("🎞 Stitching highlight clips into streaming MP4…")
        concat_argv = build_concat_args(list_file, out_path)
        rc, _, err_txt = await run_subprocess_exec(concat_argv, timeout=180.0)
        if rc == 0 and await file_io(_sample_artifact_ready, out_path):
            await _release_sample_scratch(seg_paths, list_file)
            return out_path, segments, drawtext_fallback_used
        if has_audio and not opts.mute:
            concat_aac = [
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                "-f", "concat", "-safe", "0", "-i", str(list_file),
                "-c:v", "copy", "-c:a", "aac", "-b:a", "128k",
                "-movflags", "+faststart", out_path,
            ]
            rc_aac, _, _ = await run_subprocess_exec(concat_aac, timeout=180.0)
            if rc_aac == 0 and await file_io(_sample_artifact_ready, out_path):
                await _release_sample_scratch(seg_paths, list_file)
                return out_path, segments, drawtext_fallback_used

        rc_mkv, _, err_mkv = await run_subprocess_exec(build_concat_args(list_file, out_mkv), timeout=180.0)
        if rc_mkv != 0 or not await file_io(_sample_artifact_ready, out_mkv):
            raise RuntimeError(f"Sample concat failed: {err_mkv.strip() or err_txt.strip() or f'exit {rc_mkv}'}")
        await _release_sample_scratch(seg_paths, list_file)
        return out_mkv, segments, drawtext_fallback_used


# ---------------------------------------------------------------------------
# Feature B#2: /crftest Multi-Point CRF Sample Tester
# ---------------------------------------------------------------------------


_AV1_CRFTEST_PREVIEW_PROFILES = frozenset((
    "av1_railway720", "av1_railway720_hq", "av1_railway720_hq_lowmem",
    "av1_railway720_fast", "av1_railway720_uhd8",
))


def parse_crftest_profile_args(args_str: str | None) -> tuple[str | None, str]:
    """Read the optional stock AV1 preview selector, preserving other args."""
    original = args_str or ""
    tokens = _tokenize_cli(original)
    profile = None
    kept = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok.lower() in ("-profile", "--profile"):
            if profile is not None:
                raise ValueError("Specify only one preview profile")
            if i + 1 >= len(tokens) or tokens[i + 1].startswith("-"):
                raise ValueError(f"Missing value after {tok}")
            profile = tokens[i + 1].strip().lower()
            if profile not in _AV1_CRFTEST_PREVIEW_PROFILES:
                raise ValueError(
                    "AV1 preview profile must be av1_railway720, "
                    "av1_railway720_hq, av1_railway720_hq_lowmem, av1_railway720_fast or av1_railway720_uhd8"
                )
            i += 2
            continue
        kept.append(tok)
        i += 1
    return profile, shlex.join(kept) if profile else original


def crftest_profile_template(name: str) -> str:
    """Resolve an unchanged stock AV1 profile without activating it."""
    from bot.utils.preset_utils import BUILTIN_PRESETS, get_preset

    if name not in _AV1_CRFTEST_PREVIEW_PROFILES:
        raise ValueError("Unknown AV1 preview profile")
    entry = get_preset(name)
    command = BUILTIN_PRESETS[name]["command"]
    if not entry or entry.get("custom") or entry.get("command") != command:
        raise ValueError("AV1 preview profile is unavailable or modified; restore the stock profile first")
    return command


def _stock_av1_sample_gop(template: str, meta: dict[str, Any]) -> int | None:
    """Mirror the enabled streaming GOP for unchanged AV1 recipes at known cadence."""
    from bot.utils.intel_settings import get_runtime_flag, get_runtime_media_setting
    from bot.utils.preset_utils import BUILTIN_PRESETS

    if not any(template == BUILTIN_PRESETS[name]["command"]
               for name in _AV1_CRFTEST_PREVIEW_PROFILES):
        return None
    fps = _parse_positive_float(meta.get("fps"))
    if not fps or not get_runtime_flag("stream_faststart_gop"):
        return None
    # /crftest does not apply the full job's optional FPS transform.
    # Do not infer a matching GOP when that transform would change cadence.
    if get_runtime_flag("smart_fps_cap"):
        cap = _parse_positive_float(get_runtime_media_setting("smart_fps_max", 60))
        if not cap or fps > cap:
            return None
    return max(24, round(min(fps, 75.0) * 4))


def crftest_quality_options(base_template: str | None) -> tuple[list[int], int]:
    """Return default CRFs and valid upper bound for the sampled encoder.

    Keep legacy behavior for non-SVT templates. The SVT path tests around
    the selected CRF, not H.26x defaults that can inflate the AV1 samples.
    """
    if not base_template:
        return [24, 27, 30], 51
    settings = extract_base_encoder_settings(base_template)
    if settings["vcodec"].lower() != "libsvtav1" or settings["rc_flag"] != "-crf":
        return [24, 27, 30], 51
    from bot.utils.target_size import _extract_numeric_crf, software_crf_upper_bound

    ceiling = software_crf_upper_bound(settings["vcodec"])
    selected = _extract_numeric_crf(base_template)
    center = round(selected[1]) if selected and selected[0] in ("-crf", "-crf:v") else 38
    start = max(0, min(ceiling - 4, center - 2))
    return [start, start + 2, start + 4], ceiling


def parse_crftest_args(
    args_str: str | None, *, base_template: str | None = None,
) -> tuple[list[int], int, float, str | None, list[str]]:
    """Parse options using the sampled encoder's quality range, when known."""
    defaults, max_crf = crftest_quality_options(base_template)
    tokens = _tokenize_cli(args_str or "")
    crfs: list[int] = []
    points = 3
    clip_s = 5.0
    preset: str | None = None
    positional: list[str] = []

    def _add_crfs(raw_spec: str):
        for part in raw_spec.split(","):
            part = part.strip()
            if not part:
                continue
            val = int(part)
            if val < 0 or val > max_crf:
                raise ValueError(f"CRF must be 0..{max_crf}, got {val}")
            if val not in crfs:
                crfs.append(val)

    i = 0
    while i < len(tokens):
        tok = tokens[i]
        low = tok.lower()
        if low in ("-c", "--crf", "--crfs"):
            if i + 1 >= len(tokens):
                raise ValueError(f"Missing value after {tok}")
            i += 1
            _add_crfs(tokens[i])
        elif low in ("-n", "--points"):
            if i + 1 >= len(tokens):
                raise ValueError(f"Missing value after {tok}")
            i += 1
            points = max(1, min(6, int(tokens[i])))
        elif low in ("-d", "--clip"):
            if i + 1 >= len(tokens):
                raise ValueError(f"Missing value after {tok}")
            i += 1
            clip_s = float(tokens[i])
            if not math.isfinite(clip_s):
                raise ValueError("-d clip seconds must be finite")
            clip_s = max(2.0, min(20.0, clip_s))
        elif low in ("-t", "--total"):
            if i + 1 >= len(tokens):
                raise ValueError(f"Missing value after {tok}")
            i += 1
            total_s = float(tokens[i])
            if not math.isfinite(total_s):
                raise ValueError("-t total seconds must be finite")
            total_s = max(4.0, min(45.0, total_s))
            clip_s = max(2.0, total_s / max(1, points))
        elif low in ("-pre", "--preset"):
            if i + 1 >= len(tokens):
                raise ValueError(f"Missing value after {tok}")
            i += 1
            preset = tokens[i].strip()
        elif re.fullmatch(r"\d+(?:,\d+)*", tok):
            _add_crfs(tok)
        elif tok.startswith("-") and not is_http_url(tok):
            raise ValueError(f"Unknown option: {tok}")
        else:
            positional.append(tok)
        i += 1

    if not crfs:
        crfs = defaults
    crfs = crfs[:6]
    return crfs, points, clip_s, preset, positional


def _sanitize_crftest_vf(vf_raw: str) -> str:
    """Clean HW upload stages and external subtitle burn-in filters from a template -vf string."""
    from bot.utils.video_filters import _split_top_level_commas
    from bot.workers.encoders.encode import _clean_hw_vf_string

    cleaned = _clean_hw_vf_string(vf_raw)
    if not cleaned:
        return ""
    kept: list[str] = []
    for part in _split_top_level_commas(cleaned):
        p = part.strip()
        if not p:
            continue
        if p.lower().startswith(("subtitles=", "ass=", "movie=", "libass=")):
            continue
        kept.append(p)
    return ",".join(kept)


def extract_base_encoder_settings(template: str) -> dict[str, Any]:
    """Extract codec, preset, pix_fmt, safe -vf filters, and rate-control flag style from an FFmpeg template."""
    from bot.utils.video_filters import _detect_cmd_video_target
    from bot.workers.encoders.encode import (
        map_preset_for_sw_codec,
        sanitize_ffmpeg_template,
    )

    vcodec = "libx265"
    preset = "ultrafast"
    explicit_preset = False
    pix_fmt = None
    rc_flag = "-crf"
    extra_v_args: list[str] = []
    vf_filters: list[str] = []
    thread_caps: dict[str, int] = {}

    cleaned_tpl = sanitize_ffmpeg_template(template)
    try:
        tokens = shlex.split(cleaned_tpl, posix=True)
    except ValueError:
        tokens = cleaned_tpl.split()

    first_input = next((j for j, tok in enumerate(tokens) if tok == "-i"), len(tokens))
    last_input = max((j for j, tok in enumerate(tokens) if tok == "-i"), default=-1)
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        nxt = tokens[i + 1] if i + 1 < len(tokens) else None
        if tok in ("-threads", "-threads:v", "-threads:v:0", "-filter_threads") and nxt:
            if tok == "-filter_threads":
                kind = "filter_threads"
            elif i < first_input:
                kind = "decoder_threads"
            elif i > last_input + 1:
                kind = "encoder_threads"
            else:
                kind = None
            if kind is not None:
                try:
                    cap = int(nxt)
                except ValueError:
                    cap = 0
                if cap > 0:
                    thread_caps[kind] = min(thread_caps.get(kind, cap), cap)
            i += 2
            continue
        # Codec/preset/quality options before the final input do not
        # describe its output encoder. Keep decoder-thread caps above.
        if last_input >= 0 and i <= last_input + 1:
            i += 1
            continue
        if tok in ("-c:v", "-codec:v", "-vcodec", "-c:v:0", "-codec:v:0") and nxt:
            vcodec = nxt
            i += 2
            continue
        if tok in ("-preset", "-preset:v") and nxt:
            preset = nxt
            explicit_preset = True
            i += 2
            continue
        if tok in ("-pix_fmt",) and nxt:
            pix_fmt = nxt
            i += 2
            continue
        if tok in ("-crf", "-cq", "-qp", "-global_quality", "-crf:v", "-cq:v", "-qp:v", "-global_quality:v") and nxt:
            rc_flag = tok.removesuffix(":v")
            i += 2
            continue
        if tok in ("-vf", "-filter:v") and nxt:
            cleaned_vf = _sanitize_crftest_vf(nxt)
            if cleaned_vf:
                vf_filters.append(cleaned_vf)
            i += 2
            continue
        if tok in ("-tune", "-profile:v", "-x265-params", "-x264-params", "-svtav1-params", "-g", "-g:v") and nxt:
            # The single-video sample keeps an explicit output GOP instead
            # of silently measuring a different encoder keyframe interval.
            extra_v_args.extend(["-g" if tok == "-g:v" else tok, nxt])
            i += 2
            continue
        i += 1

    output_codec, output_pix_fmt, _ = _detect_cmd_video_target(tokens)
    vcodec = output_codec or vcodec
    pix_fmt = output_pix_fmt or pix_fmt
    if "svtav1" in vcodec.lower():
        preset = map_preset_for_sw_codec(vcodec, preset if explicit_preset else "8")
        # The nested dictionary may override an external quality option.
        # Inspect the complete template so unsupported per-stream or
        # duplicate dictionaries cannot silently produce misleading tests.
        output_start = last_input + 2 if last_input >= 0 else 0
        if svt_nested_crf(tokens[output_start:]) is not None:
            rc_flag = "-crf"

    if any(tag in vcodec.lower() for tag in ("_nvenc", "_qsv", "_amf", "_vaapi")) and rc_flag == "-crf":
        rc_flag = "-cq" if "_nvenc" in vcodec.lower() else "-global_quality"

    return {
        "vcodec": vcodec,
        "preset": preset,
        "pix_fmt": pix_fmt,
        "rc_flag": rc_flag,
        "extra_v_args": extra_v_args,
        "vf": ",".join(vf_filters) if vf_filters else None,
        "thread_caps": thread_caps if vcodec.lower() == "libsvtav1" else {},
    }


def build_crf_updated_template(template: str, new_crf: float) -> str:
    """Safely update -crf / -cq / -qp / -global_quality inside an active FFmpeg command template.

    Uses 1-decimal precision for libx264/libx265 (which natively support fractional CRF) and
    `math.ceil()` for integer-only encoders so target-size encodes err safely *under* target.
    Strips conflicting `-b:v` rate-control flags when overriding with CRF.
    """
    from bot.workers.encoders.encode import (
        _find_ffmpeg_output_pos,
        _find_ffmpeg_token_index,
        sanitize_ffmpeg_template,
    )

    src = sanitize_ffmpeg_template(template)
    if not src:
        return src
    crf_f = float(new_crf)
    low_src = src.lower()
    from bot.utils.video_filters import _detect_cmd_video_target

    vcodec, _, _ = _detect_cmd_video_target(src)
    supports_fractional = ("libx264" in vcodec or "libx265" in vcodec) and not any(
        hw in vcodec for hw in ("_nvenc", "_qsv", "_vaapi", "_amf", "svtav1", "libaom")
    )
    if supports_fractional and abs(crf_f - round(crf_f)) > 1e-6:
        crf_str = f"{round(crf_f, 1):g}"
    else:
        crf_str = str(int(math.ceil(crf_f)))

    # Preserve `-b:v 0` when NVENC CQ / VBR mode (`-cq` or `-rc vbr`) is active; strip other `-b:v` rates
    keep_nvenc_zero_bv = (
        re.search(r"(?:^|\s)-cq(?::v)?(?:\s|$)", low_src) is not None
        or ("_nvenc" in low_src and re.search(r"(?:^|\s)-rc(?::v)?\s+vbr\b", low_src) is not None)
    )
    if keep_nvenc_zero_bv:
        src_no_bv = re.sub(
            r"(?:^|\s)-b:v(?::\d+)?\s+(?!0(?:\s|$))\S+",
            "",
            src,
            flags=re.IGNORECASE,
        ).strip()
    else:
        src_no_bv = re.sub(r"(?:^|\s)-b:v(?::\d+)?\s+\S+", "", src, flags=re.IGNORECASE).strip()
    if src_no_bv:
        src = src_no_bv

    if "libsvtav1" in vcodec:
        tokens = shlex.split(src, posix=True)
        output_start = max((i + 2 for i, tok in enumerate(tokens[:-1]) if tok == "-i"), default=0)
        nested = rewrite_svt_nested_crf(tokens[output_start:], crf_f)
        if nested is not None:
            # An explicit SVT dictionary is authoritative. Keep its
            # option order, input args and original wrapper untouched.
            return " ".join(shlex.quote(tok) if tok != "{}" else '"{}"' for tok in tokens[:output_start] + nested)

    pattern = re.compile(r"(-(?:crf|cq|qp|global_quality)(?::v)?\s+)(\d+(?:\.\d+)?)", re.IGNORECASE)
    if pattern.search(src):
        return pattern.sub(rf"\g<1>{crf_str}", src, count=1)

    try:
        tokens = shlex.split(src, posix=True)
        ff_idx = _find_ffmpeg_token_index(tokens)
        scan_start = (ff_idx + 1) if ff_idx is not None else 0
        last_in_end = scan_start
        for idx in range(scan_start, len(tokens)):
            if str(tokens[idx]).lower() == "-i" and idx + 1 < len(tokens):
                last_in_end = idx + 2

        out_tokens = []
        inserted = False
        i = 0
        while i < len(tokens):
            tok = tokens[i]
            out_tokens.append(tok)
            if (
                i >= last_in_end
                and tok.lower() in ("-c:v", "-codec:v", "-vcodec")
                and i + 1 < len(tokens)
                and not inserted
            ):
                out_tokens.append(tokens[i + 1])
                codec_low = tokens[i + 1].lower()
                if "_nvenc" in codec_low:
                    flag_name = "-cq"
                elif "_qsv" in codec_low or "_amf" in codec_low or "_vaapi" in codec_low:
                    flag_name = "-global_quality"
                else:
                    flag_name = "-crf"
                out_tokens.extend([flag_name, crf_str])
                inserted = True
                i += 2
                continue
            i += 1
        if not inserted:
            ins_pos = _find_ffmpeg_output_pos(out_tokens)
            out_tokens[ins_pos:ins_pos] = ["-crf", crf_str]
        return " ".join(shlex.quote(t) if t != "{}" else '"{}"' for t in out_tokens)
    except ValueError:
        return f"{src} -crf {crf_str}"


async def _run_crftest_encoder(argv):
    """Guard disposable AV1 CRF tests independently of the main encode."""
    if "libsvtav1" not in argv:
        return await run_subprocess_exec(argv, timeout=300.0)
    from bot.utils.av1_probe_admission import prepare_av1_optional_probe, require_fresh_av1_probe_headroom
    from bot.utils.probe_memory import run_watched_probe
    from bot.utils.telemetry import read_container_memory

    argv, floor = await prepare_av1_optional_probe(argv)
    if floor is None:
        return await run_subprocess_exec(argv, timeout=300.0)
    # Use the explicitly bounded memory observation that admitted this probe.
    # A second default telemetry read can lose the cgroup limit and disable
    # the in-flight watcher.
    memory = await require_fresh_av1_probe_headroom(floor)

    async def operation():
        return await run_subprocess_exec(argv, timeout=300.0)

    return await run_watched_probe(
        operation, memory=memory, read_memory=read_container_memory, stage="av1_crftest", strict_av1_cgroup=True,
    )


async def run_crftest(
    src: str,
    work_dir: str,
    crfs: list[int],
    base_template: str,
    *,
    points: int = 3,
    clip_s: float = 5.0,
    preset_override: str | None = None,
    on_status: Callable[[str], Any] | None = None,
) -> dict[str, Any]:
    """Run multi-point sample CRF test and project full-file sizes."""
    _, max_crf = crftest_quality_options(base_template)
    if not crfs or any(type(q) is not int or not 0 <= q <= max_crf for q in crfs):
        raise ValueError(f"CRF must be 0..{max_crf}")
    await file_io(os.makedirs, work_dir, exist_ok=True)
    # All generated clips are disposable; isolate them from any files the
    # caller already owns in work_dir and clean them on every exit.
    async with get_media_tool_semaphore(), temporary_directory(dir=work_dir, prefix="crftest-") as scratch_dir:
        meta = await probe_media_details(src)
        video_start, duration = _visual_sampling_interval(meta)
        if duration <= 0:
            raise ValueError("Could not determine video duration for CRF test.")
        source_duration = meta["duration"] or duration

        from bot.workers.encoders.encode import (
            _HW_PIX_FMTS,
            detect_hw_encoder_failure,
            map_preset_for_sw_codec,
            rewrite_hw_to_sw_command,
        )

        active_template = base_template
        sw_template, hw_pair = rewrite_hw_to_sw_command(base_template)
        fell_back_to_sw = False
        tmpl_low = str(base_template or "").lower()
        needs_device_fallback = bool(
            hw_pair
            and (
                hw_pair[0].endswith("_vaapi")
                or any(
                    fl in tmpl_low
                    for fl in ("-vaapi_device", "-init_hw_device", "-hwaccel", "-filter_hw_device", "hwupload")
                )
            )
        )
        if needs_device_fallback:
            active_template = sw_template
            fell_back_to_sw = True
            LOGS.info(
                "[sample_utils] Rewriting HW template (%s -> %s) for /crftest without HW device flags.",
                hw_pair[0],
                hw_pair[1],
            )

        settings = extract_base_encoder_settings(active_template)
        sample_gop = (
            _stock_av1_sample_gop(active_template, meta)
            if "-g" not in settings["extra_v_args"] else None
        )
        if sample_gop is not None:
            settings["extra_v_args"].extend(["-g", str(sample_gop)])
        if preset_override:
            settings["preset"] = map_preset_for_sw_codec(settings["vcodec"], preset_override) if "svtav1" in settings["vcodec"].lower() else preset_override

        sample_opts = SampleOptions(
            total_duration=min(duration, points * clip_s),
            segments=points if duration >= 6.0 else 1,
            clip_duration=clip_s if duration >= 6.0 else min(duration, clip_s),
            trim_start_pct=15.0 if duration >= 30.0 else 5.0,
            trim_end_pct=15.0 if duration >= 30.0 else 5.0,
            fast=True,
            mute=True,
            stamp=False,
            resolution=0,
        )
        segments = [(video_start + seek, length) for seek, length in compute_sample_segments(duration, sample_opts)]
        if not segments:
            raise ValueError("Unable to compute test sample segments.")

        slice_parts: list[str] = []
        actual_sample_dur = 0.0
        for idx, (st_s, dur_s) in enumerate(segments):
            part_path = os.path.join(scratch_dir, f"slice_{idx:02d}.mkv")
            argv = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y"]
            if is_http_url(src):
                argv.extend(["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5"])
            argv.extend([
                "-ss", f"{st_s:.3f}", "-i", str(src), "-t", f"{dur_s:.3f}",
                "-map", "0:V:0", "-c:v", "copy", "-an", "-sn", "-avoid_negative_ts", "make_zero",
                part_path,
            ])
            rc, _, err_txt = await run_subprocess_exec(argv, timeout=120.0)
            if rc != 0 or not await file_io(os.path.isfile, part_path) or await file_io(os.path.getsize, part_path) == 0:
                raise RuntimeError(f"Sample slice extraction failed: {err_txt.strip() or f'exit {rc}'}")
            slice_parts.append(part_path)
            part_dur = 0.0
            try:
                p_meta = await probe_media_details(part_path, timeout=15.0)
                part_dur = p_meta["duration"]
            except Exception:
                part_dur = 0.0
            actual_sample_dur += part_dur if part_dur > 0 else dur_s

        master_slice = os.path.join(scratch_dir, "crftest_input.mkv")
        if len(slice_parts) == 1:
            master_slice = slice_parts[0]
        else:
            list_path = os.path.join(scratch_dir, "slices.txt")
            await file_io(Path(list_path).write_text,
                "\n".join(
                    "file '" + os.path.abspath(p).replace("'", r"'\''") + "'"
                    for p in slice_parts
                ) + "\n",
                encoding="utf-8",
            )
            rc, _, err_txt = await run_subprocess_exec(build_concat_args(list_path, master_slice), timeout=120.0)
            if rc != 0 or not await file_io(os.path.isfile, master_slice) or await file_io(os.path.getsize, master_slice) == 0:
                raise RuntimeError(f"Sample slice concat failed: {err_txt.strip() or f'exit {rc}'}")
            # The master is complete. Slices and concat list are no longer
            # needed and can otherwise double scratch usage for the CRF loop.
            for consumed in (*slice_parts, list_path):
                try:
                    await file_io(Path(consumed).unlink, missing_ok=True)
                except OSError as exc:
                    LOGS.debug("[sample_utils] Failed to release CRF scratch: %s", exc)

        if actual_sample_dur <= 0:
            actual_sample_dur = sum(d for _, d in segments)

        audio_bps = _strip_audio_for_estimate(meta["audio_streams"])
        proj_audio_bytes = int((audio_bps / 8.0) * source_duration) if audio_bps > 0 else 0
        source_size = int(meta["size_bytes"] or 0)
        # Keep the test encoder's existing options so size projections
        # remain comparable; independently budget decoder and scaling work.
        threads = 2 if _active_encode_count() > 0 else None
        input_threads = _sample_ffmpeg_threads()

        def _build_crftest_argv(cur_settings: dict[str, Any], crf_val: int, test_out: str) -> list[str]:
            # Resource limits are ceilings, never a reason to raise a named
            # AV1 recipe's explicit lower decoder/filter/encoder budget.
            caps = cur_settings.get("thread_caps", {})
            decoder = min(input_threads, caps.get("decoder_threads", input_threads))
            filters = min(input_threads, caps.get("filter_threads", input_threads))
            output_threads = threads
            if "encoder_threads" in caps:
                output_threads = min(threads or 2, caps["encoder_threads"])
            extra = list(cur_settings.get("extra_v_args") or [])
            nested = (rewrite_svt_nested_crf(extra, crf_val)
                      if str(cur_settings["vcodec"]).lower() == "libsvtav1" else None)
            cmd_argv = [
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                "-threads", str(decoder), "-filter_threads", str(filters),
                "-i", master_slice,
                "-map", "0:V:0",
                "-c:v", str(cur_settings["vcodec"]),
                "-preset", str(cur_settings["preset"]),
            ]
            if nested is None:
                cmd_argv.extend([str(cur_settings["rc_flag"]), str(crf_val)])
            else:
                extra = nested
            if cur_settings.get("vf"):
                cmd_argv.extend(["-vf", str(cur_settings["vf"])])
            pix_fmt_val = cur_settings.get("pix_fmt")
            if pix_fmt_val and str(pix_fmt_val).lower() not in _HW_PIX_FMTS:
                cmd_argv.extend(["-pix_fmt", str(pix_fmt_val)])
            if extra:
                cmd_argv.extend(extra)
            if output_threads:
                cmd_argv.extend(["-threads", str(output_threads)])
            cmd_argv.extend(["-an", test_out])
            return cmd_argv

        results: list[dict[str, Any]] = []
        for idx, crf_val in enumerate(crfs):
            if on_status:
                await on_status(f"🧪 Testing `{settings['vcodec']}` preset `{settings['preset']}` `{settings['rc_flag']} {crf_val}` (`{idx + 1}/{len(crfs)}`)…")
            test_out = os.path.join(scratch_dir, f"crf_{crf_val}.mp4")
            argv = _build_crftest_argv(settings, crf_val, test_out)

            t0 = time.monotonic()
            rc, _, err_txt = await _run_crftest_encoder(argv)
            elapsed_s = max(0.1, time.monotonic() - t0)
            if (
                (rc != 0 or not await file_io(os.path.isfile, test_out) or await file_io(os.path.getsize, test_out) == 0)
                and hw_pair is not None
                and not fell_back_to_sw
                and detect_hw_encoder_failure(err_txt, None, argv)
            ):
                LOGS.warning(
                    "[sample_utils] HW /crftest (%s) failed at init; falling back to SW (%s).",
                    hw_pair[0],
                    hw_pair[1],
                )
                fell_back_to_sw = True
                settings = extract_base_encoder_settings(sw_template)
                if preset_override:
                    settings["preset"] = (
                        map_preset_for_sw_codec(settings["vcodec"], preset_override)
                        if "svtav1" in settings["vcodec"].lower()
                        else preset_override
                    )
                if on_status:
                    await on_status(f"♻️ HW unavailable; retrying with `{settings['vcodec']}` preset `{settings['preset']}` `{settings['rc_flag']} {crf_val}`…")
                argv = _build_crftest_argv(settings, crf_val, test_out)
                t0 = time.monotonic()
                rc, _, err_txt = await _run_crftest_encoder(argv)
                elapsed_s = max(0.1, time.monotonic() - t0)
            if rc != 0 or not await file_io(os.path.isfile, test_out) or await file_io(os.path.getsize, test_out) == 0:
                raise RuntimeError(f"CRF {crf_val} test encode failed: {err_txt.strip() or f'exit {rc}'}")

            if "libsvtav1" in argv:
                from bot.utils.av1_probe_admission import validate_av1_probe_output

                await validate_av1_probe_output(test_out, run_subprocess_exec,
                                                expected_duration=actual_sample_dur, require_video_duration=True)
            sample_bytes = await file_io(os.path.getsize, test_out)
            # The report only uses size and elapsed time, not the encoded
            # test file. Keep at most one such output on disk at a time.
            try:
                await file_io(Path(test_out).unlink, missing_ok=True)
            except OSError as exc:
                LOGS.debug("[sample_utils] Failed to release CRF output: %s", exc)
            video_bps = (sample_bytes * 8.0) / actual_sample_dur
            proj_video_bytes = int((sample_bytes / actual_sample_dur) * duration)
            proj_total_bytes = proj_video_bytes + proj_audio_bytes
            pct_vs_source = ((proj_total_bytes - source_size) / source_size) * 100.0 if source_size > 0 else None
            results.append({
                "crf": crf_val,
                "sample_bytes": sample_bytes,
                "projected_bytes": proj_total_bytes,
                "est_bitrate_kbps": (video_bps * duration / source_duration + audio_bps) / 1000.0,
                "pct_vs_source": pct_vs_source,
                "elapsed_s": elapsed_s,
            })

        return {
            "source_duration": source_duration,
            "source_size": source_size,
            "sample_duration": actual_sample_dur,
            "segments": segments,
            "vcodec": settings["vcodec"],
            "preset": settings["preset"],
            "rc_flag": settings["rc_flag"],
            "results": results,
            **({"sample_gop": sample_gop} if sample_gop is not None else {}),
        }


def format_crftest_report(report: dict[str, Any], filename: str) -> str:
    from bot.utils.ui_utils import html_escape

    rows = [
        f"{'CRF':<5} {'Sample':<9} {'Proj Full':<11} {'Bitrate':<11} {'vs Source'}",
        f"{'-'*5} {'-'*9} {'-'*11} {'-'*11} {'-'*10}",
    ]
    for row in report["results"]:
        vs_src = f"{row['pct_vs_source']:+.1f}%" if row["pct_vs_source"] is not None else "N/A"
        rows.append(
            f"{row['crf']!s:<5} "
            f"{hbs(row['sample_bytes']):<9} "
            f"{hbs(row['projected_bytes']):<11} "
            f"{row['est_bitrate_kbps']:.0f} kbps{'':<3} "
            f"{vs_src}"
        )
    table_txt = "\n".join(rows)
    lines = [
        f"<b>🧪 CRF Sample Test —</b> <code>{html_escape(sanitize_filename(filename))}</code>",
        f"<b>Codec:</b> <code>{html_escape(report['vcodec'])}</code> | "
        f"<b>Preset:</b> <code>{html_escape(report['preset'])}</code> | "
        f"<b>Sample:</b> <code>{len(report['segments'])} clips (~{report['sample_duration']:.0f}s)</code>",
        "",
        f"<pre><code>{html_escape(table_txt)}</code></pre>",
        f"<b>Duration:</b> <code>{html_escape(format_hms(report['source_duration']))}</code> | "
        f"<b>Source:</b> <code>{html_escape(hbs(report['source_size']) if report['source_size'] else 'Unknown')}</code>",
        "<i>(Projected full sizes typically vary ±15–20% by scene complexity.)</i>",
    ]
    sample_gop = report.get("sample_gop")
    if type(sample_gop) is int and 24 <= sample_gop <= 300:
        lines.append(f"<i>Streaming GOP: {sample_gop} frames in the sample.</i>")
    # The worker already records encode-only elapsed time. Surface it
    # separately from size predictions and avoid a misleading job ETA.
    sample_duration = report.get("sample_duration")
    speed_rows = []
    if type(sample_duration) in (int, float) and math.isfinite(sample_duration) and sample_duration > 0:
        for row in report["results"]:
            elapsed = row.get("elapsed_s")
            if type(elapsed) in (int, float) and math.isfinite(elapsed) and elapsed > 0:
                speed = sample_duration / elapsed
                if math.isfinite(speed):
                    speed_rows.append(f"CRF {row['crf']}: {elapsed:.1f}s · {speed:.2f}x")
    if speed_rows:
        lines.extend([
            "",
            "<b>Sample encode speed:</b>",
            "<code>" + html_escape("\n".join(speed_rows)) + "</code>",
            "<i>Measured for the sample; excludes sample preparation, not a full-job ETA.</i>",
        ])
        if report.get("vcodec") == "libsvtav1":
            lines.append("<i>AV1 samples may use tighter resource limits than a full encode.</i>")
    return "\n".join(lines)


def parse_crftest_est_args(args_str: str | None) -> tuple[bool, list[str]]:
    """Return `(is_est_subcommand, remaining_positional_tokens)` for `/crftest est`."""
    tokens = _tokenize_cli(args_str or "")
    if not tokens:
        return False, []
    if tokens[0].strip().lower() in ("est", "estimate", "whatif", "-est", "--est"):
        return True, tokens[1:]
    return False, []


async def run_compression_estimator(
    src: str,
    work_dir: str,
    *,
    active_template: str | None = None,
    on_status: Callable[[str], Any] | None = None,
) -> dict[str, Any]:
    """Run a low-RAM sequential 3x2s multi-profile projection for `/crftest est`."""
    await file_io(os.makedirs, work_dir, exist_ok=True)
    async with get_media_tool_semaphore():
        meta = await probe_media_details(src)
        video_start, duration = _visual_sampling_interval(meta)
        source_duration = meta.get("duration") or duration
        if duration <= 0:
            raise ValueError("Could not determine video duration for estimator.")

        source_size = int(meta.get("size_bytes") or 0)
        if source_size <= 0 and await file_io(os.path.isfile, src):
            try:
                source_size = await file_io(os.path.getsize, src)
            except OSError:
                source_size = 0
        src_height = int(meta.get("height") or 0)

        from bot.utils.history_utils import estimate_job_seconds
        from bot.utils.preset_utils import BUILTIN_PRESETS
        from bot.utils.target_size import (
            _build_probe_video_args,
            _estimate_audio_bytes,
            _extract_numeric_crf,
            _run_probe_slices,
        )
        from bot.workers.encoders.encode import rewrite_hw_to_sw_command

        if duration >= 8.0:
            slices = [(min(duration * position, duration - 2.0), 2.0) for position in (0.20, 0.50, 0.80)]
        else:
            slice_d = min(duration, max(0.5, min(2.0, duration / 2.0)))
            slices = [(0.0, slice_d)]
        slices = [(video_start + seek, length) for seek, length in slices]
        sampled_s = sum(d for _, d in slices)
        scale_factor = max(1.0, duration / max(0.5, sampled_s))

        fast_cmd = BUILTIN_PRESETS["hevc720_fast"]["command"]
        tenbit_cmd = BUILTIN_PRESETS["hevc720_10bit"]["command"]

        specs: list[dict[str, Any]] = [
            {
                "key": "fast",
                "preset_name": "hevc720_fast",
                "label": "Fast (720p 8-bit)",
                "template": fast_cmd,
                "target_h": min(src_height, 720) if src_height > 0 else 720,
            },
            {
                "key": "10bit",
                "preset_name": "hevc720_10bit",
                "label": "10-bit (720p HEVC)",
                "template": tenbit_cmd,
                "target_h": min(src_height, 720) if src_height > 0 else 720,
            },
        ]

        norm_active = " ".join(str(active_template or "").split())
        is_distinct_active = bool(
            norm_active
            and norm_active not in (" ".join(fast_cmd.split()), " ".join(tenbit_cmd.split()))
            and "copy" not in (extract_base_encoder_settings(norm_active).get("vcodec") or "").lower()
        )
        if is_distinct_active:
            specs.append({
                "key": "active",
                "preset_name": None,
                "label": "Active Template",
                "template": str(active_template),
                "target_h": src_height or None,
            })
        else:
            specs.append({
                "key": "copy",
                "preset_name": None,
                "label": "Copy (Original)",
                "template": "",
                "is_copy": True,
                "target_h": src_height or None,
            })

        # The same software video probe may appear in a built-in profile
        # and an audio-only customization of the active template. Keep
        # measurements local to this estimator call and only reuse an exact
        # argv match on an unchanged regular source file.
        measured_video: dict[tuple, int] = {}

        async def local_identity():
            if not is_distinct_active or is_http_url(src):
                return None
            try:
                st = await file_io(os.stat, src)
            except OSError:
                return None
            if not stat.S_ISREG(st.st_mode):
                return None
            return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)

        results: list[dict[str, Any]] = []
        failed_profiles: dict[str, str] = {}
        async with temporary_directory(dir=work_dir, prefix="est_", ignore_cleanup_errors=True) as probe_dir:
            total_steps = len(specs)
            for idx, spec in enumerate(specs, start=1):
                if spec.get("is_copy"):
                    results.append({
                        "key": spec["key"],
                        "label": spec["label"],
                        "preset_name": None,
                        "projected_bytes": source_size,
                        "saved_pct": 0.0 if source_size > 0 else None,
                        "eta_seconds": 0.0,
                        "eta_approx": False,
                        "is_copy": True,
                    })
                    continue

                if on_status:
                    await on_status(f"📊 Estimating `{spec['label']}` (`{idx}/{total_steps}`)…")

                tmpl = str(spec["template"])
                sw_tmpl, hw_pair = rewrite_hw_to_sw_command(tmpl)
                tmpl_low = tmpl.lower()
                if hw_pair and (
                    hw_pair[0].endswith("_vaapi")
                    or any(fl in tmpl_low for fl in ("-vaapi_device", "-init_hw_device", "-hwaccel", "-filter_hw_device", "hwupload"))
                ):
                    tmpl = sw_tmpl

                settings = extract_base_encoder_settings(tmpl)
                enc_args, rc_flag = _build_probe_video_args(settings)
                if "-threads" not in [str(x).lower() for x in enc_args]:
                    enc_args.extend(["-threads", "2"])
                crf_info = _extract_numeric_crf(tmpl)
                crf_val = float(crf_info[1]) if crf_info is not None else 28.0

                audio_bytes = _estimate_audio_bytes(tmpl, source_duration, meta)
                try:
                    identity = await local_identity() if settings.get("vcodec") == "libx265" else None
                    probe_key = (identity, tuple(enc_args), rc_flag, crf_val, tuple(slices))
                    slice_video_bytes = (
                        measured_video.get(probe_key)
                        if identity is not None and spec["key"] == "active"
                        else None
                    )
                    if slice_video_bytes is None:
                        slice_video_bytes = await asyncio.wait_for(
                            _run_probe_slices(
                                src,
                                enc_args,
                                rc_flag,
                                slices,
                                crf_val,
                                probe_dir,
                                spec["key"],
                                timeout_per_slice=25.0,
                            ),
                            timeout=60.0,
                        )
                        if slice_video_bytes <= 0:
                            raise RuntimeError("Empty compression sample")
                        if identity is not None and spec["key"] != "active" and await local_identity() == identity:
                            measured_video[probe_key] = slice_video_bytes
                except (OSError, RuntimeError, TimeoutError) as exc:
                    failed_profiles[spec["key"]] = spec["label"]
                    LOGS.debug("Compression probe unavailable for %s: %s", spec["key"], exc)
                    continue
                est_video_bytes = int(round(slice_video_bytes * scale_factor))
                overhead = int(round((est_video_bytes + audio_bytes) * 0.02))
                proj_total = est_video_bytes + audio_bytes + overhead
                saved_pct = ((source_size - proj_total) / source_size) * 100.0 if source_size > 0 else None
                eta_s, eta_approx = estimate_job_seconds(
                    duration,
                    preset=spec.get("preset_name"),
                    codec=settings.get("vcodec"),
                    height=spec.get("target_h"),
                )
                results.append({
                    "key": spec["key"],
                    "label": spec["label"],
                    "preset_name": spec.get("preset_name"),
                    "projected_bytes": proj_total,
                    "saved_pct": saved_pct,
                    "eta_seconds": eta_s,
                    "eta_approx": eta_approx,
                    "is_copy": False,
                })

        if not any(not row["is_copy"] for row in results):
            raise RuntimeError("No compression profile could be measured.")
        return {
            "failed_profiles": failed_profiles,
            "source_duration": source_duration,
            "source_size": source_size,
            "slices": slices,
            "sample_duration": sampled_s,
            "results": results,
        }


def format_estimator_report(report: dict[str, Any], filename: str) -> str:
    """Format the 3-profile compression estimator card in concise HTML."""
    from bot.utils.ui_utils import html_escape

    rows = [
        f"{'Profile':<19} {'Projected':<10} {'Savings':<9} {'Est Time'}",
        f"{'-'*19} {'-'*10} {'-'*9} {'-'*9}",
    ]
    for item in report.get("results") or []:
        lbl = str(item.get("label") or item.get("key") or "Profile")[:19]
        proj_b = int(item.get("projected_bytes") or 0)
        proj_str = hbs(proj_b) if proj_b > 0 else "N/A"
        sp = item.get("saved_pct")
        if sp is None:
            sav_str = "N/A"
        elif abs(sp) < 0.05:
            sav_str = "0.0%"
        else:
            sav_str = f"{sp:+.1f}%"
        eta_s = float(item.get("eta_seconds") or 0.0)
        eta_str = "0s" if item.get("is_copy") or eta_s <= 0 else f"~{format_hms(eta_s)}"
        rows.append(f"{lbl:<19} {proj_str:<10} {sav_str:<9} {eta_str}")

    for label in (report.get("failed_profiles") or {}).values():
        rows.append(f"{str(label)[:19]:<19} Unavailable")

    table_txt = "\n".join(rows)
    src_b = int(report.get("source_size") or 0)
    lines = [
        f"<b>📊 What-If Compression Estimator —</b> <code>{html_escape(sanitize_filename(filename))}</code>",
        f"<b>Source:</b> <code>{html_escape(hbs(src_b) if src_b > 0 else 'Unknown')}</code> | "
        f"<b>Duration:</b> <code>{html_escape(format_hms(float(report.get('source_duration') or 0.0)))}</code> | "
        f"<b>Probe:</b> <code>{len(report.get('slices') or [])}×2s</code>",
        "",
        f"<pre><code>{html_escape(table_txt)}</code></pre>",
        "<i>Tap a button below to queue this video with that preset or skip.</i>"
        if any(row.get("key") in {"fast", "10bit"} for row in report.get("results") or [])
        else "<i>No measured queue preset is available for this file.</i>",
    ]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Feature B#4: /trim and /split Helpers
# ---------------------------------------------------------------------------


@dataclass
class TrimOptions:
    start_s: float | None = None
    end_s: float | None = None
    chapter: int | None = None
    list_chapters: bool = False
    reencode: bool = False
    crf: int = 23


def parse_trim_args(args_str: str | None) -> tuple[TrimOptions, list[str]]:
    opts = TrimOptions()
    tokens = _tokenize_cli(args_str or "")
    pos: list[str] = []
    time_vals: list[float] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        low = tok.lower()
        if low in ("-ch", "--chapter"):
            if i + 1 >= len(tokens):
                raise ValueError(f"Missing chapter number after {tok}")
            i += 1
            opts.chapter = int(tokens[i])
            if opts.chapter < 1:
                raise ValueError("Chapter index must be >= 1")
        elif low in ("-chapters", "--chapters", "-l"):
            opts.list_chapters = True
        elif low in ("-enc", "--enc", "-reencode"):
            opts.reencode = True
        elif low in ("-q", "--crf"):
            if i + 1 >= len(tokens):
                raise ValueError(f"Missing value after {tok}")
            i += 1
            opts.crf = max(0, min(51, int(tokens[i])))
        elif tok.startswith("-") and not is_http_url(tok):
            raise ValueError(f"Unknown option: {tok}")
        else:
            if is_http_url(tok):
                pos.append(tok)
            else:
                try:
                    time_vals.append(parse_time_to_seconds(tok))
                except ValueError:
                    pos.append(tok)
        i += 1

    if len(time_vals) >= 2:
        opts.start_s, opts.end_s = time_vals[0], time_vals[1]
    elif len(time_vals) == 1:
        opts.start_s = time_vals[0]

    return opts, pos


@dataclass
class SplitOptions:
    minutes: float | None = None
    by_chapters: bool = False
    reencode: bool = False
    crf: int = 23


def parse_split_args(args_str: str | None) -> tuple[SplitOptions, list[str]]:
    opts = SplitOptions()
    tokens = _tokenize_cli(args_str or "")
    pos: list[str] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        low = tok.lower()
        if low in ("-m", "--minutes"):
            if i + 1 >= len(tokens):
                raise ValueError(f"Missing minutes after {tok}")
            i += 1
            val = float(tokens[i])
            if val <= 0 or not math.isfinite(val * 60.0):
                raise ValueError("-m minutes must be finite and > 0")
            opts.minutes = val
        elif low in ("-ch", "--chapters"):
            opts.by_chapters = True
        elif low in ("-enc", "--enc"):
            opts.reencode = True
        elif low in ("-q", "--crf"):
            if i + 1 >= len(tokens):
                raise ValueError(f"Missing value after {tok}")
            i += 1
            opts.crf = max(0, min(51, int(tokens[i])))
        elif tok.startswith("-") and not is_http_url(tok):
            raise ValueError(f"Unknown option: {tok}")
        else:
            pos.append(tok)
        i += 1
    if not opts.by_chapters and opts.minutes is None:
        opts.minutes = 10.0
    return opts, pos


def build_trim_ffmpeg_args(
    src: str,
    out_path: str,
    start_s: float,
    end_s: float,
    *,
    reencode: bool = False,
    crf: int = 23,
    has_audio: bool = True,
) -> list[str]:
    """Build safe FFmpeg argv for cutting `[start_s, end_s]` cleanly."""
    clip_dur = max(0.001, end_s - start_s)
    argv = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-nostats", "-progress", "pipe:1"]
    http_flags = ["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5"] if is_http_url(src) else []

    if not reencode:
        is_mkv = str(out_path).lower().endswith(".mkv")
        is_native_mp4 = (
            str(out_path).lower().endswith(".mp4")
            and str(src).split("?", 1)[0].lower().endswith(".mp4")
        )
        keep_language_tracks = is_mkv or is_native_mp4
        argv.extend(http_flags)
        argv.extend([
            "-ss", f"{start_s:.3f}",
            "-i", str(src),
            "-t", f"{clip_dur:.3f}",
            "-map", "0:V:0",
            "-map", "0:a?" if keep_language_tracks else "0:a:0?",
            "-map", "0:s?" if keep_language_tracks else "0:s:0?",
            *(["-map", "0:t?"] if is_mkv else []),
            "-c", "copy",
            "-avoid_negative_ts", "make_zero",
        ])
    else:
        pre_seek = max(0.0, start_s - 5.0)
        post_seek = max(0.0, start_s - pre_seek)
        argv.extend(http_flags)
        argv.extend(["-ss", f"{pre_seek:.3f}", "-i", str(src)])
        if post_seek > 0.01:
            argv.extend(["-ss", f"{post_seek:.3f}"])
        argv.extend([
            "-t", f"{clip_dur:.3f}",
            "-map", "0:V:0",
        ])
        if has_audio:
            argv.extend(["-map", "0:a:0?", "-c:a", "aac", "-b:a", "128k"])
        else:
            argv.append("-an")
        argv.extend([
            "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2",
            "-pix_fmt", "yuv420p",
            "-c:v", "libx264",
            "-preset", "veryfast",
            "-crf", str(crf),
            "-fps_mode", "cfr",
            "-fpsmax", "60",
        ])

    if str(out_path).lower().endswith(".mp4"):
        argv.extend(["-movflags", "+faststart"])
    argv.append(str(out_path))
    return argv


MAX_MANUAL_SPLIT_PARTS = 30


class SplitPartLimitError(ValueError):
    """A manual split exceeds the existing maximum number of output parts."""

    def __init__(self):
        super().__init__(
            f"Split would produce more than {MAX_MANUAL_SPLIT_PARTS} parts "
            f"(>{MAX_MANUAL_SPLIT_PARTS} safety limit). Use larger -m duration."
        )


def compute_split_ranges(
    duration: float,
    *,
    chunk_seconds: float | None = None,
    chapters: list[dict[str, Any]] | None = None,
) -> list[tuple[float, float, str]]:
    """Build a manual split plan without exceeding its existing 30-part limit."""
    if not math.isfinite(duration):
        return []
    if chapters is not None:
        ranges: list[tuple[float, float, str]] = []
        for idx, ch in enumerate(chapters, start=1):
            st = float(ch.get("start", 0.0))
            en = float(ch.get("end", 0.0))
            if duration > 0:
                en = min(en, duration)
            if en > st + 0.2:
                if len(ranges) >= MAX_MANUAL_SPLIT_PARTS:
                    raise SplitPartLimitError()
                title = sanitize_filename(str(ch.get("title") or f"Chapter_{idx}"))
                ranges.append((st, en, f"Ch{idx:02d}_{title}"))
        return ranges

    if duration <= 0 or not chunk_seconds or chunk_seconds <= 0 or not math.isfinite(chunk_seconds):
        return []

    ranges = []
    cur = 0.0
    part = 1
    while cur < duration:
        # Reject as soon as another part is needed; previously the handler
        # rejected only after the complete list had been built on the event loop.
        if len(ranges) >= MAX_MANUAL_SPLIT_PARTS:
            raise SplitPartLimitError()
        nxt = min(duration, cur + chunk_seconds)
        if duration - nxt < 3.0:
            nxt = duration
        ranges.append((round(cur, 3), round(nxt, 3), f"Part{part:02d}"))
        cur = nxt
        part += 1
    return ranges


class TrimNoVideoFramesError(RuntimeError):
    """The requested cut did not produce any frames from the primary video."""


def _progress_has_stream_copy_output(progress: str) -> bool:
    """Detect FFmpeg 6.1.1+ `-c copy -progress pipe:1` completion when `frame=` is omitted."""
    if not progress:
        return False
    for match in re.finditer(r"(?m)^out_time_(?:us|ms)= *([0-9]+) *$", progress):
        if int(match.group(1)) > 0:
            return True
    for match in re.finditer(r"(?m)^out_time= *([0-9]{2}):([0-9]{2}):([0-9]{2}(?:\.[0-9]+)?) *$", progress):
        hrs, mins, secs = int(match.group(1)), int(match.group(2)), float(match.group(3))
        if hrs > 0 or mins > 0 or secs > 0.0:
            return True
    has_end = bool(re.search(r"(?m)^progress= *end *$", progress))
    has_bytes = bool(re.search(r"(?m)^total_size= *[1-9][0-9]* *$", progress))
    return has_end and has_bytes


async def _output_has_video_packet(out_path: str) -> bool:
    """Verify via fast 1-packet ffprobe read that a stream-copied clip actually contains video."""
    async with get_media_tool_semaphore():
        rc, stdout, _ = await run_subprocess_exec(
            [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "V:0",
                "-read_intervals",
                "%+#1",
                "-show_entries",
                "packet=pts_time,dts_time,size",
                "-of",
                "csv=p=0",
                str(out_path),
            ],
            timeout=15.0,
        )
    if rc == 0:
        return any(line.strip() for line in stdout.splitlines())
    return False


async def run_trim_clip(
    src: str,
    work_dir: str,
    start_s: float,
    end_s: float,
    *,
    out_filename: str,
    reencode: bool = False,
    crf: int = 23,
    has_audio: bool = True,
    media_details: dict[str, Any] | None = None,
) -> str:
    meta = media_details if media_details is not None else await probe_media_details(src)
    primary = next(
        (
            track for track in meta.get("video_streams") or ()
            if isinstance(track, dict) and not (track.get("disposition") or {}).get("attached_pic")
        ),
        {},
    )
    # Stream copy can seek back to a keyframe and produce stale video even
    # when the requested interval has no overlap with the primary stream.
    # Do not infer an exact boundary from Matroska duration tags.
    video_length = _parse_positive_float(primary.get("duration"))
    if video_length:
        try:
            video_start = float(primary.get("start_time")) - float((meta.get("format") or {}).get("start_time"))
        except (TypeError, ValueError, OverflowError):
            pass
        else:
            if math.isfinite(video_start) and (start_s >= video_start + video_length or end_s <= video_start):
                raise TrimNoVideoFramesError("Selected range produced no video frames.")
    await file_io(os.makedirs, work_dir, exist_ok=True)
    out_path = os.path.join(work_dir, sanitize_filename(out_filename))
    argv = build_trim_ffmpeg_args(
        src,
        out_path,
        start_s,
        end_s,
        reencode=reencode,
        crf=crf,
        has_audio=has_audio,
    )
    async with get_media_tool_semaphore():
        rc, progress, err_txt = await run_subprocess_exec(argv, timeout=600.0)
    if rc != 0 or not await file_io(os.path.isfile, out_path) or await file_io(os.path.getsize, out_path) == 0:
        raise RuntimeError(f"Trim failed: {err_txt.strip() or f'exit {rc}'}")
    # FFmpeg can exit successfully after writing only audio or container headers.
    # When FFmpeg emits `frame=` (re-encode and newer stream-copy builds), check it directly;
    # on FFmpeg 6.1.1 `-c copy` omits `frame=` and reports out_time_us/total_size/progress=end.
    has_frame_field = bool(re.search(r"(?m)^frame=", progress))
    if has_frame_field:
        if not re.search(r"(?m)^frame= *[1-9][0-9]* *$", progress):
            raise TrimNoVideoFramesError("Selected range produced no video frames.")
    elif reencode:
        raise TrimNoVideoFramesError("Selected range produced no video frames.")
    else:
        if not _progress_has_stream_copy_output(progress):
            raise TrimNoVideoFramesError("Selected range produced no video frames.")
        if not await _output_has_video_packet(out_path):
            raise TrimNoVideoFramesError("Selected range produced no video frames.")
    return out_path


TG_BOT_SPLIT_THRESHOLD_BYTES = 1950 * 1024 * 1024  # 1.904 GiB safe ceiling under 2000 MiB Telegram bot limit
TG_BOT_HARD_PART_LIMIT_BYTES = 1990 * 1024 * 1024


async def split_file_for_telegram_limit(
    filepath: str,
    work_dir: str,
    *,
    max_part_bytes: int = TG_BOT_SPLIT_THRESHOLD_BYTES,
    duration: float | None = None,
    _depth: int = 0,
    _max_depth: int = 2,
) -> list[str]:
    """Losslessly split a video exceeding Telegram's 2 GiB bot limit into keyframe-aligned parts."""
    if not await file_io(os.path.isfile, filepath):
        raise FileNotFoundError(f"Cannot split missing file: {filepath}")
    total_bytes = await file_io(os.path.getsize, filepath)
    if total_bytes <= max_part_bytes:
        return [filepath]

    dur = float(duration or 0.0)
    if dur <= 0.0:
        meta = await probe_media_details(filepath)
        dur = float(meta.get("duration") or 0.0)
    if dur <= 0.0:
        raise RuntimeError("Cannot auto-split file > 1.95 GiB without valid video duration.")

    await file_io(os.makedirs, work_dir, exist_ok=True)
    src_path = Path(filepath)
    stem = sanitize_filename(src_path.stem or "video")[:80]
    ext = src_path.suffix or ".mkv"
    ext_low = ext.lower()

    num_parts = max(2, int(math.ceil(total_bytes / float(max_part_bytes * 0.94))))
    # Even a clip shorter than ten seconds can exceed the upload budget.
    seg_time = max(0.1, dur / float(num_parts))
    # Escape literal '%' for FFmpeg's segment muxer strftime/printf template parser
    ffmpeg_stem = stem.replace("%", "%%")
    pattern = os.path.join(work_dir, f"{ffmpeg_stem} [Part %02d]{ext}")

    # Explicit safe stream mapping: `0:V` excludes attached_pic cover-art streams that crash segment muxer
    map_args = ["-map", "0:V", "-map", "0:a?", "-map", "0:s?"]
    if ext_low == ".mkv":
        map_args.extend(["-map", "0:t?"])

    seg_opts: list[str] = []
    if ext_low in (".mp4", ".m4v", ".mov"):
        seg_opts.extend(["-segment_format_options", "movflags=+faststart"])

    argv = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-i",
        str(filepath),
        *map_args,
        "-c",
        "copy",
        "-f",
        "segment",
        "-segment_time",
        f"{seg_time:.3f}",
        "-reset_timestamps",
        "1",
        "-segment_start_number",
        "1",
        *seg_opts,
        pattern,
    ]
    async with get_media_tool_semaphore():
        rc, _, err_txt = await run_subprocess_exec(argv, timeout=1800.0)
    if rc != 0:
        raise RuntimeError(f"Auto-split failed (rc={rc}): {err_txt.strip() or 'ffmpeg segment error'}")

    valid_prefixes = (f"{stem} [Part ", f"{ffmpeg_stem} [Part ")
    part_suffix = f"]{ext}"

    def list_parts():
        numbered_parts = []
        for name in os.listdir(work_dir):
            if not name.endswith(part_suffix):
                continue
            prefix = next((p for p in valid_prefixes if name.startswith(p)), None)
            if prefix is None:
                continue
            number = name[len(prefix) : -len(part_suffix)]
            if not number.isascii() or not number.isdecimal():
                continue
            path = os.path.join(work_dir, name)
            if os.path.isfile(path) and os.path.getsize(path) > 0:
                numbered_parts.append((int(number), path))
        return [path for _, path in sorted(numbered_parts)]

    parts = await file_io(list_parts)
    if not parts:
        raise RuntimeError("Auto-split produced no output parts.")

    # Verify no VBR segment exceeded hard 1990 MiB limit; if one did, sub-split with bounded recursion
    final_parts: list[str] = []
    for p in parts:
        if await file_io(os.path.getsize, p) <= TG_BOT_HARD_PART_LIMIT_BYTES or _depth >= _max_depth:
            final_parts.append(p)
            continue
        p_meta = await probe_media_details(p)
        p_dur = float(p_meta.get("duration") or 0.0)
        # A short VBR segment can still contain several usable keyframes.
        # Let the bounded split attempt decide whether a lossless cut exists.
        if not math.isfinite(p_dur) or p_dur <= 0.0:
            final_parts.append(p)
            continue
        sub_dir = os.path.join(work_dir, f"sub_{uuid.uuid4().hex[:6]}")
        sub_parts = await split_file_for_telegram_limit(
            p,
            sub_dir,
            max_part_bytes=int(max_part_bytes * 0.85),
            duration=p_dur,
            _depth=_depth + 1,
            _max_depth=_max_depth,
        )
        if len(sub_parts) <= 1:
            # Cannot split further (e.g. single long GOP); keep original part and clean sub_dir
            for sp in sub_parts:
                if sp != p:
                    try:
                        await file_io(os.remove, sp)
                    except OSError:
                        pass
            try:
                if await file_io(os.path.isdir, sub_dir) and not await file_io(os.listdir, sub_dir):
                    await file_io(os.rmdir, sub_dir)
            except OSError:
                pass
            final_parts.append(p)
            continue
        final_parts.extend(sub_parts)
        try:
            await file_io(os.remove, p)
        except OSError:
            pass
    return final_parts


