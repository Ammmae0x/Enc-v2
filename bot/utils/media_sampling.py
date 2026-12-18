"""Small, serial, cancellable FFmpeg probes. Never buffer a video in Python."""

import asyncio
import os
import re
import tempfile
from pathlib import Path
from statistics import mean

from bot.utils.telemetry import read_container_memory

_SLOT = asyncio.Semaphore(1)


async def run(*args, timeout=15, probe=False, required=False):
    async with asyncio.timeout(timeout), _SLOT:
        if not required and read_container_memory()["free_bytes"] < 128 * 1024**2:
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
        proc = await asyncio.create_subprocess_exec(
            *base,
            *map(str, args),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        buf = bytearray()
        try:
            while chunk := await proc.stdout.read(16384):
                buf.extend(chunk)
                del buf[:-131072]
            if await proc.wait():
                raise RuntimeError(buf[-512:].decode(errors="replace"))
            return buf.decode(errors="replace")
        finally:
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                await proc.communicate()


def interlaced(log):
    m = re.search(
        r"Multi frame detection:\s*TFF:\s*(\d+)\s*BFF:\s*(\d+)\s*Progressive:\s*(\d+)",
        log,
    )
    if not m:
        return False
    t, b, p = map(int, m.groups())
    return t + b + p >= 30 and t + b >= 0.70 * (t + b + p)


async def idet(src, d):
    return interlaced(
        await run(
            "-ss",
            d * 0.15,
            "-i",
            src,
            "-an",
            "-t",
            5,
            "-frames:v",
            150,
            "-vf",
            "idet",
            "-f",
            "null",
            "-",
        )
    )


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


async def edges(src, d):
    if d < 60:
        return 0, 0
    values = []
    for tail in (False, True):
        log = await run(
            "-ss",
            d - 20 if tail else 0,
            "-i",
            src,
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
    return tuple(values) if sum(values) <= d * 0.15 else (0, 0)


async def frame(src, t, path, width=320):
    await run(
        "-ss",
        max(t, 0),
        "-i",
        src,
        "-frames:v",
        1,
        "-vf",
        f"scale={width}:{width}:force_original_aspect_ratio=decrease",
        "-threads",
        1,
        path,
    )
    from PIL import Image

    with Image.open(path) as im:
        return im.convert("RGB")


async def sample(cmd, out, dest, start, length):
    args = list(cmd[cmd.index("-i") : cmd.index(out)])
    if args.count("-i") != 1 or any(
        k in args for k in ("-ss", "-t", "-to", "-pass", "-filter_complex", "-progress")
    ):
        raise ValueError("Unsupported sample template")
    if "libx265" in args:
        params = "pools=none:frame-threads=1:lookahead-threads=1"
        if "-x265-params" in args:
            args[args.index("-x265-params") + 1] += ":" + params
        else:
            args.extend(["-x265-params", params])
    if "libsvtav1" in args:
        if "-svtav1-params" in args:
            args[args.index("-svtav1-params") + 1] += ":lp=1"
        else:
            args.extend(["-svtav1-params", "lp=1"])
    await run("-ss", start, *args, "-t", length, "-threads", 1, "-y", dest, timeout=120)
    return os.stat(dest).st_size * 8 / length


async def crf_delta(cmd, out, d, rate):
    if d < 120 or not rate:
        return 0
    with tempfile.TemporaryDirectory() as tmp:
        async with asyncio.timeout(90):
            dest = Path(tmp) / ("sample" + Path(out).suffix)
            rates = [await sample(cmd, out, dest, d * f, 5) for f in (0.15, 0.50, 0.85)]
    ratio = mean(rates) / rate
    return (
        3
        if ratio > 1
        else 2
        if ratio > 0.8
        else -2
        if ratio < 0.25
        else -1
        if ratio < 0.4
        else 0
    )


async def compare_presets(src, presets, tmp):
    import time

    from bot.utils.media_profile import probe_media_profile
    from bot.utils.quality_utils import metrics
    from bot.workers.auto.transcode import _build_ffmpeg_exec

    d = (await probe_media_profile(src, raise_on_error=True))["duration"]
    if d <= 0:
        raise ValueError("Missing video duration")
    length = min(30, d)
    clip = tmp / "reference.mkv"
    await run(
        "-ss",
        min(0.35 * d, d - length),
        "-i",
        src,
        "-t",
        length,
        "-map",
        "0:v:0",
        "-map",
        "0:a:0?",
        "-c",
        "copy",
        clip,
        timeout=30,
    )
    length = min(length, (await probe_media_profile(str(clip)))["duration"])
    rows = []
    for i, preset in enumerate(presets):
        out = str(tmp / f"test-{i}.mkv")
        args = _build_ffmpeg_exec(preset["command"], str(clip), out)
        if not isinstance(args, list):
            raise TypeError("Only direct FFmpeg presets are supported")
        before = time.monotonic()
        rate = await sample(args, out, out, 0, length)
        speed = length / max(0.001, time.monotonic() - before)
        score = await metrics(str(clip), out, length)
        rows.append(
            [
                preset["name"],
                f"{score['ssim']:.4f}",
                f"{speed:.2f}x",
                f"{rate / 1000:.0f}",
                f"{rate * d / 8e6:.1f}",
            ]
        )
    return "\n".join(
        f"{label:<10} {a:<15} {b}"
        for label, a, b in zip(["Preset", "SSIM", "Speed", "kb/s", "Full MB"], *rows)
    )
