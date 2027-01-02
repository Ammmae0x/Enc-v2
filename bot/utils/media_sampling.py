"""Small, serial, cancellable FFmpeg probes. Never buffer a video in Python."""

from bot.utils.file_io import file_io, temporary_directory
from bot.utils.process_lifecycle import reap_child, spawn_child
import asyncio
import math
import os
import re
import stat
from collections import OrderedDict
from pathlib import Path
from statistics import mean

from bot.utils.telemetry import read_container_memory, require_encode_probe_headroom
from bot.utils.probe_memory import run_watched_probe

_SLOT = asyncio.Semaphore(1)
_IDET_CACHE: OrderedDict[tuple, bool] = OrderedDict()
_IDET_CACHE_MAX = 32


async def run(*args, timeout=15, probe=False, required=False, encode_sample=False, av1_probe_floor=None):
    from bot.config import _bot

    async with asyncio.timeout(timeout), _SLOT:
        mem = {}
        if not required:
            mem = read_container_memory()
            avail_b = mem.get("available_bytes")
            if avail_b is None:
                avail_b = mem.get("free_bytes", 0)
            minimum_mb = getattr(_bot, "sampling_min_free_ram_mb", 128)
            if encode_sample:
                require_encode_probe_headroom(mem, minimum_mb)
                if av1_probe_floor is not None:
                    from bot.utils.av1_probe_admission import require_fresh_av1_probe_headroom

                    mem = await require_fresh_av1_probe_headroom(av1_probe_floor)
            elif avail_b < minimum_mb * 1024**2:
                raise RuntimeError("Insufficient headroom for media sampling")
        base = (
            ["ffprobe", "-v", "error"]
            if probe
            else [
                "ffmpeg",
                "-nostdin",
                "-hide_banner",
                "-nostats",
                "-threads",
                "1",
                "-filter_threads",
                "1",
                "-filter_complex_threads",
                "1",
            ]
        )
        async def operation():
            return await _run_probe_process(base, args)

        if not required and not probe:
            return await run_watched_probe(
                operation, memory=mem, read_memory=read_container_memory,
                stage="sample_encode" if encode_sample else "media_sampling",
                strict_av1_cgroup=encode_sample and av1_probe_floor is not None,
            )
        return await operation()


async def _run_probe_process(base, args):
    proc = await spawn_child(asyncio.create_subprocess_exec,
        *base,
        *map(str, args),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    buf = bytearray()
    completed = False
    try:
        while chunk := await proc.stdout.read(16384):
            buf.extend(chunk)
            del buf[:-131072]
        returncode = await proc.wait()
        completed = True
        if returncode:
            raise RuntimeError(buf[-512:].decode(errors="replace"))
        return buf.decode(errors="replace")
    finally:
        if not completed:
            await reap_child(proc, drain=True)


def _idet_counts(log):
    summaries = re.findall(
        r"Multi frame detection:\s*TFF:\s*(\d+)\s*BFF:\s*(\d+)\s*Progressive:\s*(\d+)",
        log,
    )
    # FFmpeg can emit an initial empty report while initializing the filter.
    return tuple(map(int, summaries[-1])) if summaries else None


def _idet_decision(counts):
    if counts is None:
        return False
    t, b, p = counts
    return t + b + p >= 30 and t + b >= 0.70 * (t + b + p)


def interlaced(log):
    return _idet_decision(_idet_counts(log))


def _idet_identity(src):
    try:
        st = os.stat(src)
        if not stat.S_ISREG(st.st_mode):
            return None
        return (os.path.abspath(src), st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
    except (OSError, TypeError, ValueError):
        return None


async def idet(src, d, *, start_time=0.0, video_map="0:V:0"):
    seek = d * 0.15
    at, length = start_time + seek, min(5, d - seek)
    # Multi-pass or retried local jobs can sample the same unchanged
    # source and window. Reuse only a successful, meaningful observation,
    # not an inconclusive or failed scan; do not cache nonlocal inputs.
    local = bool(src and "://" not in str(src))
    identity = await file_io(_idet_identity, src) if local else None
    key = (identity, at, length, video_map)
    if identity is not None and key in _IDET_CACHE:
        _IDET_CACHE.move_to_end(key)
        return _IDET_CACHE[key]

    counts = _idet_counts(
        await run(
            "-ss",
            at,
            "-i",
            src,
            "-map",
            video_map,
            "-an",
            "-t",
            length,
            "-frames:v",
            150,
            "-vf",
            "idet",
            "-f",
            "null",
            "-",
        )
    )
    result = _idet_decision(counts)
    if identity is not None and counts is not None and sum(counts) >= 30:
        if await file_io(_idet_identity, src) == identity:
            _IDET_CACHE[key] = result
            _IDET_CACHE.move_to_end(key)
            while len(_IDET_CACHE) > _IDET_CACHE_MAX:
                _IDET_CACHE.popitem(last=False)
    return result


def edge(log, length, tail):
    black = [
        tuple(map(float, m))
        for m in re.findall(r"black_start:([\d.]+) black_end:([\d.]+)", log)
    ]
    starts = re.findall(r"silence_start: ([\d.]+)", log)
    ends = re.findall(r"silence_end: ([\d.]+)", log)

    def span(intervals):
        return max(
            [
                length - a if tail else b
                for a, b in intervals
                if (b >= length - 0.1 if tail else a <= 0.05)
            ]
            + [0]
        )

    return max(
        0, min(span(black), span(zip(map(float, starts), map(float, ends)))) - 0.25
    )


async def edges(src, d, max_pct=15):
    if d < 60:
        return 0, 0
    values = []
    local_input = await file_io(os.path.isfile, src)
    for tail in (False, True):
        seek = d - 20 if tail else 0
        if local_input:
            # A trim requires *both* black pictures and silence. For a local
            # file with no silence events at all in this exact window, decoding
            # 20 seconds of video cannot contribute a valid trim. Keep the
            # original combined probe for any possible silence or probe error.
            try:
                silence_log = await run(
                    "-ss", seek, "-i", src,
                    "-map", "0:a:0", "-vn", "-sn", "-dn", "-t", 20,
                    "-af", "silencedetect=n=-50dB:d=0.75", "-f", "null", "-",
                    timeout=5,
                )
            except (RuntimeError, OSError, TimeoutError):
                pass
            else:
                # Require a positive decoded-audio summary as evidence that
                # the precheck actually ran. Missing/truncated diagnostics
                # fall back instead of treating unknown audio as active.
                saw_audio = re.search(
                    r"\bvideo:\s*0(?:KiB|kB|B)\s+audio:\s*[1-9]\d*(?:\.\d+)?(?:KiB|kB|B)\b",
                    silence_log, re.IGNORECASE,
                )
                if saw_audio and "silence_start:" not in silence_log and "silence_end:" not in silence_log:
                    values.append(0)
                    continue
        log = await run(
            "-ss",
            seek,
            "-i",
            src,
            # This policy is limited to the primary picture and sole audio track.
            # FFmpeg's automatic selection can choose a larger secondary video.
            "-map",
            "0:V:0",
            "-map",
            "0:a:0",
            "-t",
            20,
            "-vf",
            "blackdetect=d=0.75:pix_th=0.06:pic_th=0.99",
            "-af",
            "silencedetect=n=-50dB:d=0.75",
            "-f",
            "null",
            "-",
        )
        values.append(edge(log, 20, tail))
    return tuple(values) if sum(values) <= d * max_pct / 100 else (0, 0)


def parse_trim_edges(log, length, *, tail):
    """Report only measured boundaries touching the outer edge of the sample."""
    black = re.findall(r"black_start:([\d.]+)\s+black_end:([\d.]+)", log)
    silence = re.findall(r"silence_(start|end):\s*([\d.]+)", log)
    audio = []
    start = None
    for marker, value in silence:
        if marker == "start":
            start = float(value)
        elif start is not None:
            audio.append((start, float(value)))
            start = None

    boundaries = {}
    for name, intervals in (("black", black), ("silence", audio)):
        for raw_start, raw_end in intervals:
            start, end = float(raw_start), float(raw_end)
            if not 0 <= start < end <= length + 0.15:
                continue
            if tail and end >= length - 0.15 and start > 0.05:
                boundaries[name] = start
            elif not tail and start <= 0.05 and end < length - 0.15:
                boundaries[name] = end
    return boundaries


async def detect_trim_range(path, duration, *, has_audio):
    """Probe two small, sequential windows and return absolute edit points."""
    if not math.isfinite(duration) or duration < 2:
        return {}
    if not await file_io(os.path.isfile, path):
        raise ValueError("Trim detection requires a local media file")
    length = min(20.0, duration / 2)
    detected = {}
    for tail, seek in ((False, 0.0), (True, duration - length)):
        audio = (
            ["-map", "0:a:0", "-af", "silencedetect=n=-50dB:d=0.75"] if has_audio else ["-an"]
        )
        log = await run(
            "-ss", f"{seek:.3f}", "-i", path, "-map", "0:V:0", *audio,
            "-sn", "-dn", "-t", f"{length:.3f}",
            "-vf", "scale=320:180,blackdetect=d=0.75:pix_th=0.06:pic_th=0.99",
            "-threads", 1, "-f", "null", "-", timeout=12,
        )
        for name, timestamp in parse_trim_edges(log, length, tail=tail).items():
            start, end = detected.get(name, (0.0, duration))
            detected[name] = (start, seek + timestamp) if tail else (timestamp, end)
    return detected


def display_frame_scale(max_width: int, max_height: int, *, allow_upscale: bool = False) -> str:
    """Fit square-pixel stills to the video's display ratio, within the size bound."""
    max_width, max_height = (max(2, int(size) // 2 * 2) for size in (max_width, max_height))
    # Still-image viewers do not generally use a video's sample aspect ratio.
    # Apply SAR to the pixels before resetting it, including on older FFmpeg.
    display_width = "(iw*if(gt(sar,0),sar,1))"
    fit = f"min({max_width}/{display_width},{max_height}/ih)"
    if not allow_upscale:
        fit = f"min(1,{fit})"
    w = f"max(2,2*round({display_width}*{fit}/2))"
    h = f"max(2,2*round(ih*{fit}/2))"
    return f"scale=w='{w}':h='{h}',setsar=1"


class FrameUnavailable(FileNotFoundError):
    """FFmpeg completed a still extraction without producing a frame."""


async def frame(src, t, path, width=320):
    await run(
        "-ss",
        max(t, 0),
        "-i",
        src,
        "-map",
        "0:V:0",
        "-frames:v",
        1,
        "-vf",
        display_frame_scale(width, width, allow_upscale=True),
        "-threads",
        1,
        path,
    )
    def _load_rgb():
        from PIL import Image

        try:
            with Image.open(path) as im:
                return im.convert("RGB")
        except FileNotFoundError as exc:
            raise FrameUnavailable("No decoded picture at requested sample time") from exc

    return await file_io(_load_rgb)


async def sample(cmd, out, dest, start, length):
    args = list(cmd[cmd.index("-i") : cmd.index(out)])
    while "-progress" in args:
        i = args.index("-progress")
        if i + 1 >= len(args) or args[i + 1].startswith("-"):
            raise ValueError("Missing progress destination")
        del args[i : i + 2]
    if args.count("-i") != 1 or any(
        k in args
        for k in (
            "-ss",
            "-t",
            "-to",
            "-pass",
            "-filter_complex",
        )
    ):
        raise ValueError("Unsupported sample template")
    if "libx265" in args:
        params = "pools=none:frame-threads=1:lookahead-threads=1:rc-lookahead=10"
        if "-x265-params" in args:
            args[args.index("-x265-params") + 1] += ":" + params
        else:
            args.extend(["-x265-params", params])
    if "libsvtav1" in args:
        from bot.workers.encoders.encode_cmd import bound_svtav1_probe_params

        positions = [i for i, arg in enumerate(args) if arg == "-svtav1-params"]
        if not positions:
            args.extend(["-svtav1-params", bound_svtav1_probe_params()])
        for i in positions:
            if i + 1 >= len(args) or args[i + 1].startswith("-"):
                raise ValueError("Missing SVT sample parameters")
            args[i + 1] = bound_svtav1_probe_params(args[i + 1])
    if "libx264" in args or "libx264rgb" in args:
        args.extend(["-rc-lookahead", "8"])
    probe_args = ["-ss", start, *args, "-t", length, "-threads", 1, "-y", dest]
    if "libsvtav1" in args:
        from bot.utils.av1_probe_admission import prepare_av1_optional_probe, validate_av1_probe_output
        from bot.utils.sample_utils import run_subprocess_exec

        bounded, floor = await prepare_av1_optional_probe(["ffmpeg", "-threads:v", "1", *probe_args])
        await run(*bounded[1:], timeout=120, encode_sample=True, av1_probe_floor=floor)
        await validate_av1_probe_output(dest, run_subprocess_exec, expected_duration=length)
    else:
        await run(*probe_args, timeout=120, encode_sample=True)
    return (await file_io(os.stat, dest)).st_size * 8 / length


async def crf_delta(cmd, out, d, rate, settings=None, *, start_time=0.0):
    s = settings or {}
    if d <= 0 or d < s.get("sample_crf_min_duration", 120) or not rate:
        return 0
    length = min(5, d)
    rates = []
    async with temporary_directory() as tmp:
        try:
            async with asyncio.timeout(90):
                dest = Path(tmp) / ("sample" + Path(out).suffix)
                for f in (0.15, 0.50, 0.85):
                    rates.append(await sample(cmd, out, dest, start_time + min(d * f, d - length), length))
        except TimeoutError:
            # asyncio's deadline can raise an empty TimeoutError. Report a
            # bounded progress count without an FFmpeg command or media path.
            # External task cancellation still propagates unchanged.
            raise TimeoutError(
                f"CRF sampling timed out ({len(rates)}/3 samples completed; 90s total budget)"
            ) from None
    ratio = mean(rates) / rate
    low, mid, high, very_high = {
        "balanced": (0.25, 0.4, 0.8, 1),
        "quality": (0.35, 0.5, 0.9, 1.1),
        "compact": (0.15, 0.30, 0.70, 0.90),
    }[s.get("sample_crf_profile", "balanced")]
    lower, upper = s.get("sample_crf_min_delta", -2), s.get("sample_crf_max_delta", 3)
    if ratio < low:
        return lower
    if ratio < mid:
        return max(lower, -1)
    if ratio > very_high:
        return upper
    return min(upper, 2) if ratio > high else 0


def _aligned_window_delta(current, candidate):
    """Worst SSIM delta only when exactly the same source spans were measured."""
    if not current or not candidate or len(current) != len(candidate):
        return None
    if any(a[:2] != b[:2] or not math.isfinite(a[2]) or not math.isfinite(b[2])
           for a, b in zip(current, candidate)):
        return None
    return min(b[2] - a[2] for a, b in zip(current, candidate))


def _preset_sample_summary(samples, *, length, current_requested, window_scores=None):
    """Describe measured tradeoffs without recommending a codec from size alone."""
    _, leader = max(
        enumerate(samples),
        key=lambda item: (
            item[1][1] / (item[1][3] * length / 8e6),
            item[1][1], item[1][2], -item[0],
        ),
    )
    lines = ["SSIM/MB leader · " + leader[0] + " (efficiency only)"]
    current_index = next((i for i, row in enumerate(samples) if row[0] == "current"), None)
    if current_index is not None:
        _, fidelity, speed, rate = samples[current_index]
        lines.append("Vs current sample · ΔSSIM · Speed · Size")
        matches = []
        for i, (name, score, sample_speed, sample_rate) in enumerate(samples):
            if name == "current":
                continue
            lines.append(
                f"{name} · {score - fidelity:+.6f} · "
                f"{(sample_speed / speed - 1) * 100:+.1f}% · "
                f"{(sample_rate / rate - 1) * 100:+.1f}%"
            )
            comparable = score >= fidelity
            if window_scores is not None:
                delta = _aligned_window_delta(window_scores[current_index], window_scores[i])
                if delta is None:
                    lines.append(f"{name} · aligned windows unavailable")
                else:
                    lines.append(f"{name} · worst window ΔSSIM {delta:+.6f}")
                comparable = comparable and delta is not None and delta >= 0
            if comparable and sample_speed >= speed and sample_rate <= rate:
                matches.append(name)
        if window_scores is None:
            label = "all three sample metrics"
            success = "Not worse on all three sample metrics"
        else:
            label = "all aligned sample windows, speed and size"
            success = "Not worse across aligned sample windows, speed and size"
        if matches:
            lines.append(success + " · " + ", ".join(matches))
        else:
            lines.append("No alternative matched " + label + ".")
    elif current_requested:
        lines.append("Current sample unavailable; no baseline deltas.")
    lines.append("Limited sample with bounded resources, not a full encode or every-frame fidelity test.")
    return lines


async def compare_presets(src, presets, tmp, duration=30, at=35):
    import time

    from bot.utils.media_profile import (
        probe_media_profile,
        visual_track_duration,
        visual_track_start_offset,
    )
    from bot.utils.quality_utils import metrics
    from bot.workers.auto.transcode import _build_ffmpeg_exec

    profile = await probe_media_profile(src, raise_on_error=True)
    d = visual_track_duration(profile)
    if d <= 0:
        raise ValueError("Missing video duration")
    if not 2 <= len(presets) <= 4 or not 10 <= duration <= 60 or not 5 <= at <= 90:
        raise ValueError("Invalid comparison parameters")
    length = min(duration, d)
    clip = tmp / "reference.mkv"
    await run(
        "-ss",
        visual_track_start_offset(profile) + min(at / 100 * d, d - length),
        "-i",
        src,
        "-t",
        length,
        "-map",
        "0:V:0",
        "-map",
        "0:a:0?",
        "-c",
        "copy",
        clip,
        timeout=30,
    )
    length = min(length, visual_track_duration(await probe_media_profile(str(clip))))
    if length <= 0:
        raise ValueError("Missing clip duration")
    rows = []
    samples = []
    window_scores = []
    for i, preset in enumerate(presets):
        out = str(tmp / f"test-{i}.mkv")
        try:
            args = _build_ffmpeg_exec(preset["command"], str(clip), out)
            if not isinstance(args, list):
                raise TypeError("Only direct FFmpeg presets are supported")
            before = time.monotonic()
            rate = await sample(args, out, out, 0, length)
            speed = length / max(0.001, time.monotonic() - before)
            score = await metrics(str(clip), out, length, include_windows=True)
            if (not math.isfinite(rate) or rate <= 0 or score.get("ssim") is None
                    or not math.isfinite(score["ssim"])):
                raise ValueError("Empty comparison sample")
        except (TypeError, ValueError, RuntimeError, TimeoutError):
            rows.append([preset["name"], "sample failed"])
            continue
        finally:
            await file_io(Path(out).unlink, missing_ok=True)
        samples.append((preset["name"], score["ssim"], speed, rate))
        window_scores.append(score.get("ssim_windows"))
        rows.append(
            [
                preset["name"],
                f"{score['ssim']:.4f}",
                f"{speed:.2f}x",
                f"{rate / 1000:.0f}",
                f"{rate * (profile.get('duration') or d) / 8e6:.1f}",
            ]
        )
    if not samples:
        raise ValueError("No successful comparison samples")
    table = ["Preset · SSIM · Speed · kb/s · Full MB"]
    table.extend(" · ".join(row) for row in rows)
    table.extend(_preset_sample_summary(
        samples, length=length, window_scores=window_scores,
        current_requested=any(preset["name"] == "current" for preset in presets),
    ))
    return "\n".join(table)


