"""Post-encode contracts and optional bounded comparisons."""

import asyncio
import logging
import math
import os
import tempfile
from pathlib import Path
from statistics import mean

from bot.utils.compare_utils import parse_psnr_stderr, parse_ssim_stderr
from bot.utils.media_profile import invalidate_media_profile, probe_media_profile
from bot.utils.media_sampling import frame, run

LOG = logging.getLogger(__name__)


async def sanity(out, expected, need_audio):
    try:
        if os.stat(out).st_size <= 0:
            return False, "Empty output"
        invalidate_media_profile(out)
        p = await probe_media_profile(out, raise_on_error=True)
        if (
            not p["video_streams"]
            or (p["video_streams"][0].get("disposition") or {}).get("attached_pic")
            or min(p["width"], p["height"]) <= 0
        ):
            return False, "Missing or invalid video stream"
        if p["duration"] <= 0 or (
            expected > 0 and abs(p["duration"] - expected) > expected * 0.025
        ):
            return (
                False,
                f"Duration mismatch ({p['duration']:.2f}s vs {expected:.2f}s expected)",
            )
        if need_audio and not p["has_audio"]:
            return False, "Missing expected audio"
        count = p["video_streams"][0].get("nb_frames")
        if count in (None, "N/A", ""):
            count = await run(
                "-select_streams",
                "V:0",
                "-read_intervals",
                "%+#100",
                "-count_frames",
                "-show_entries",
                "stream=nb_read_frames",
                "-of",
                "default=nw=1:nk=1",
                out,
                probe=True,
                required=True,
            )
        if not str(count).strip().isdigit() or int(count) <= 0:
            return False, "No video frames"
        return True, None
    except (OSError, RuntimeError, ValueError, TypeError, KeyError) as exc:
        return False, f"Output probe failed: {exc}"


async def metrics(src, out, d, offset=0, windows=(0.15, 0.5, 0.85)):
    if d <= 0:
        raise ValueError("Missing duration")
    scores = []
    async with asyncio.timeout(60):
        for f in windows:
            length = min(5, d)
            t = min(d - length, d * f)
            normalize = "setpts=PTS-STARTPTS,fps=12,scale=480:270:flags=bilinear,setsar=1,format=yuv420p,split"
            graph = f"[0:v]{normalize}[a][b];[1:v]{normalize}[c][d];[a][c]ssim=shortest=1[s];[b][d]psnr=shortest=1[p]"
            log = await run(
                "-ss",
                t + offset,
                "-t",
                length,
                "-i",
                src,
                "-ss",
                t,
                "-t",
                length,
                "-threads",
                1,
                "-i",
                out,
                "-filter_complex",
                graph,
                "-map",
                "[s]",
                "-map",
                "[p]",
                "-an",
                "-f",
                "null",
                "-",
                timeout=20,
            )
            s, p = parse_ssim_stderr(log), parse_psnr_stderr(log)
            if s is None or p is None:
                raise ValueError("No aligned quality samples")
            scores.append((s, p))
    psnr = mean(p for _, p in scores)
    return {
        "ssim": round(mean(s for s, _ in scores), 6),
        "psnr": round(psnr, 3) if math.isfinite(psnr) else "inf",
    }


async def measure_and_retry(src, out, d, info, s, cmd, execute):
    from bot.utils.target_size import _extract_numeric_crf, replace_crf_in_command

    offset = info.get("source_offset", info.get("trim", (0, 0))[0])
    info.update(await metrics(src, out, d, offset))
    if info["ssim"] >= s["quality_ssim_threshold"]:
        return
    LOG.warning("Low SSIM %.4f for %s", info["ssim"], out)
    if (
        not s["auto_quality_retry"]
        or info.get("quality_retry")
        or not isinstance(cmd, list)
        or out not in cmd
        or "-pass" in cmd
        or "-b:v" in cmd
    ):
        return
    crf = _extract_numeric_crf(cmd)
    if not crf or crf[0] != "-crf" or crf[1] < 2:
        return
    info["quality_retry"] = True
    with tempfile.TemporaryDirectory(dir=Path(out).parent) as tmp:
        candidate = str(Path(tmp) / Path(out).name)
        args = replace_crf_in_command(cmd, crf[1] - 2)
        args[args.index(out)] = candidate
        await execute(args, candidate)
        if info.get("retry_cancelled"):
            return
        valid, _ = await sanity(candidate, d, info.get("need_audio"))
        if valid:
            new = await metrics(src, candidate, d, offset)
            if new["ssim"] > info["ssim"]:
                os.replace(candidate, out)
                invalidate_media_profile(out)
                info.update(new, crf=crf[1] - 2)


async def send_strip(client, requester, owners, channel, path):
    for recipient in dict.fromkeys([requester, *owners]):
        try:
            if int(recipient) > 0:
                await asyncio.wait_for(client.send_photo(int(recipient), str(path)), 10)
                break
        except Exception as exc:
            LOG.warning("Diff DM failed: %s", exc, exc_info=True)
    if channel:
        await asyncio.wait_for(client.send_photo(channel, str(path)), 10)


async def visual(src, out, d, info, client, requester, conf, s):
    from PIL import Image, ImageDraw

    with tempfile.TemporaryDirectory() as tmp:
        canvas = Image.new("RGB", (652, 644), "#10151b")
        draw = ImageDraw.Draw(canvas)
        for col, path in enumerate((src, out)):
            p = await probe_media_profile(path)
            x = col * 326 + 3
            label = "Source" if not col else "Encoded"
            draw.text(
                (x, 5),
                f"{label} {p['width']}x{p['height']}  {p['size_bytes'] / 1e6:.1f} MB  {p['bitrate_bps'] / 1000:.0f} kb/s",
            )
            for row, f in enumerate((0.15, 0.5, 0.85)):
                t = d * f + (
                    0 if col else info.get("source_offset", info.get("trim", (0, 0))[0])
                )
                image = await frame(path, t, Path(tmp) / f"{col}-{row}.png")
                image.thumbnail((320, 180))
                canvas.paste(image, (x + (320 - image.width) // 2, 32 + row * 192))
                draw.text((x, 32 + row * 192), f"{t:.1f}s")
        savings = 100 * (1 - os.stat(out).st_size / max(1, os.stat(src).st_size))
        draw.text((5, 615), f"Savings {savings:.1f}%   SSIM {info.get('ssim', '-')}")
        result = Path(tmp) / "comparison.jpg"
        canvas.save(result, quality=82)
        await send_strip(
            client,
            requester,
            str(conf.OWNER).split(),
            conf.LOG_CHANNEL if s["visual_diff_log_channel"] else None,
            result,
        )
