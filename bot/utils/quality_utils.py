"""Post-encode contracts and optional bounded comparisons."""

from bot.utils.file_io import file_io, temporary_directory
import asyncio
import inspect
import logging
import math
import os
from contextlib import ExitStack
from html import escape
from pathlib import Path
from statistics import mean

from bot.utils.compare_utils import parse_psnr_stderr, parse_ssim_stderr
from bot.utils.media_profile import (
    invalidate_media_profile,
    probe_media_profile,
    source_trim_offset,
    visual_track_duration,
    visual_track_seek_window,
    visual_track_start_offset,
)
from bot.utils.media_sampling import FrameUnavailable, frame, run

LOG = logging.getLogger(__name__)


class QualityComparisonTimeout(TimeoutError):
    """An incomplete comparison; no partial score may be promoted."""


async def sanity(out, expected, need_audio, *, reference=None, picture_duration=None):
    from bot.config import _bot

    tolerance = getattr(_bot, "sanity_duration_tol_pct", 2.5) / 100
    try:
        if (await file_io(os.stat, out)).st_size <= 0:
            return False, "Empty output"
        invalidate_media_profile(out)
        p = await probe_media_profile(out, raise_on_error=True)
        if p.get("av1_decode_error") is True:
            return False, "Invalid AV1 bitstream reported by output probe"
        if (
            not p["video_streams"]
            or (p["video_streams"][0].get("disposition") or {}).get("attached_pic")
            or min(p["width"], p["height"]) <= 0
        ):
            return False, "Missing or invalid video stream"
        from bot.utils.media_timing import check_picture_duration, elapsed_container_duration

        if reason := check_picture_duration(p, picture_duration, tolerance):
            return False, reason
        duration = elapsed_container_duration(p)
        if duration <= 0 or (
            expected > 0 and abs(duration - expected) > expected * tolerance
        ):
            return (
                False,
                f"Duration mismatch ({duration:.2f}s vs {expected:.2f}s expected)",
            )
        if need_audio and not p["has_audio"]:
            return False, "Missing expected audio"
        if reference is not None:
            # A CRF-only retry must not lose picture time compared with the
            # existing output. A full-length audio track can otherwise hide
            # a truncated video from the container-duration check above.
            previous = await probe_media_profile(reference)
            _, before_picture = visual_track_seek_window(previous)
            _, retry_picture = visual_track_seek_window(p)
            if before_picture > 0 and retry_picture < before_picture * (1.0 - tolerance):
                return False, (
                    f"Retry video duration too short ({retry_picture:.2f}s vs "
                    f"{before_picture:.2f}s existing picture)"
                )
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


def _comparison_window(source_profile, output_profile, d, offset):
    """Return independent seek origins and the duration both pictures share."""
    # Treat trim as a lower bound in the source timeline. When video starts
    # later, align the first picture with the first picture in the output
    # instead of treating unrelated audio lead-in as a video offset.
    source_picture = visual_track_start_offset(source_profile)
    source_start = max(source_picture, offset)
    output_start = visual_track_start_offset(output_profile)
    source_length = visual_track_duration(source_profile)
    output_length = visual_track_duration(output_profile)
    if source_length:
        d = min(d, source_picture + source_length - source_start)
    if output_length:
        d = min(d, output_length)
    if d <= 0:
        raise ValueError("No overlapping video for comparison")
    return source_start, output_start, d


def _equivalent_psnr(scores):
    """Equal-window MSE equivalent; perfect windows contribute zero error.

    Use the lowest finite dB as a stable reference. Arithmetic dB averaging
    would incorrectly report infinity when just one window is perfect.
    """
    values = tuple(p for _, p in scores)
    finite = tuple(p for p in values if math.isfinite(p))
    if not finite:
        return float("inf")
    lowest = min(finite)
    relative_mse = sum(10.0 ** (-(p - lowest) / 10.0) for p in finite) / len(values)
    return lowest - 10.0 * math.log10(relative_mse)


def _replace_measured_quality(info, measurement, **extra):
    # An accepted retry is a new artifact; never keep the old sample spans if
    # a replacement measurement could not provide them.
    info.pop("ssim_windows", None)
    info.update(measurement, **extra)


async def metrics(
    src,
    out,
    d,
    offset=0,
    windows=(0.15, 0.5, 0.85),
    *,
    src_crop: str | None = None,
    src_tonemap: str | None = None,
    include_windows: bool = False,
):
    if d <= 0:
        raise ValueError("Missing duration")
    source_profile, output_profile = await asyncio.gather(
        probe_media_profile(src), probe_media_profile(out)
    )
    source_start, output_start, d = _comparison_window(
        source_profile, output_profile, d, offset
    )
    scores = []
    src_pre = ""
    if src_crop and str(src_crop).strip().lower().startswith("crop="):
        src_pre += f"{str(src_crop).strip()},"
    src_tone = ""
    if src_tonemap:
        tm_low = str(src_tonemap).lower()
        algo = "mobius" if "mobius" in tm_low else ("reinhard" if "reinhard" in tm_low else "hable")
        from bot.utils.video_filters import _resolve_hdr_zscale_input_params

        params = _resolve_hdr_zscale_input_params(source_profile)
        src_tone = f"zscale=t=linear:npl=100{params},format=gbrpf32le,zscale=p=bt709,tonemap=tonemap={algo}:desat=0,zscale=t=bt709:m=bt709:r=tv,"
    length = min(5, d)
    sample_clock = "setpts=PTS-STARTPTS,fps=12,"
    normalize_pixels = "scale=480:270:flags=bilinear,setsar=1,format=yuv420p,split"
    normalize = sample_clock + normalize_pixels
    # Tonemapping is a per-frame pixel transform; at >=24fps the 12fps
    # comparison discards at least half the frames on typical CFR sources.
    # Sample first so we never do expensive linear RGB work for those frames.
    # Keep crop before sampling (it may depend on input-frame coordinates),
    # and retain the old order for low/unknown frame rates to avoid extra work.
    fps = source_profile.get("fps") or 0
    if src_tone and isinstance(fps, (int, float)) and fps >= 24 and math.isfinite(fps):
        source_chain = src_pre + sample_clock + src_tone + normalize_pixels
    else:
        source_chain = src_pre + src_tone + normalize
    graph = f"[0:V:0]{source_chain}[a][b];[1:V:0]{normalize}[c][d];[a][c]ssim=shortest=1[s];[b][d]psnr=shortest=1[p]"
    positions = tuple(min(d - length, d * f) for f in windows)
    measured = {}
    budget = asyncio.timeout(60)
    try:
        async with budget:
            for t in positions:
                if t in measured:
                    # Several nominal windows can clamp to the exact same span,
                    # especially for phone clips <= 5s. Keep the original
                    # weighting while reusing its already-measured quality.
                    scores.append(measured[t])
                    continue
                log = await run(
                    "-ss",
                    t + source_start,
                    "-t",
                    length,
                    "-i",
                    src,
                    "-ss",
                    t + output_start,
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
                measured[t] = (s, p)
                scores.append(measured[t])
    except TimeoutError:
        # The disposable runner reaps children before unwinding. Never
        # reduce the sample count or return a partial score as a quality pass.
        stage = "total" if budget.expired() else "window"
        raise QualityComparisonTimeout(
            f"Quality comparison timed out ({len(measured)}/{len(set(positions))} distinct "
            f"windows completed; {stage} deadline; 20s/window, 60s total budget)"
        ) from None
    psnr = _equivalent_psnr(scores)
    result = {
        "ssim": round(mean(s for s, _ in scores), 6),
        "psnr": round(psnr, 3) if math.isfinite(psnr) else "inf",
    }
    if include_windows:
        # Keep only distinct measured spans, keyed by source seek and
        # duration. Their microsecond precision matches FFmpeg time units.
        result["ssim_windows"] = tuple(
            (round(source_start + t, 6), round(length, 6), score[0])
            for t, score in measured.items()
        )
    return result


async def measure_and_retry(src, out, d, info, s, cmd, execute):
    from bot.utils.target_size import _extract_numeric_crf, replace_crf_in_command

    offset = source_trim_offset(info)
    _replace_measured_quality(
        info,
        await metrics(
            src,
            out,
            d,
            offset,
            src_crop=info.get("autocrop_filter"),
            src_tonemap=info.get("hdr_tonemap"),
            include_windows=True,
        ),
    )
    if info["ssim"] >= s["quality_ssim_threshold"]:
        return
    LOG.warning("Low SSIM %.4f for %s", info["ssim"], out)
    # Keep the warning actionable when policy retains the current artifact.
    # Log only fixed labels; a caller-provided skip detail may contain paths.
    if not s["auto_quality_retry"]:
        skip_reason = "disabled"
    elif info.get("quality_retry_skipped"):
        skip_reason = "preflight"
    elif not isinstance(cmd, list) or out not in cmd:
        skip_reason = "unsupported_command"
    elif "-pass" in cmd or "-b:v" in cmd:
        skip_reason = "fixed_rate_control"
    else:
        skip_reason = None
    if skip_reason:
        LOG.info("[quality_retry] skipped | reason=%s", skip_reason)
        return
    crf = _extract_numeric_crf(cmd)
    if (
        not crf
        or crf[0] not in ("-crf", "-qp", "-cq")
        or sum(cmd.count(k) for k in ("-crf", "-qp", "-cq")) != 1
    ):
        LOG.info("[quality_retry] skipped | reason=unsupported_rate_control")
        return
    attempts = info.get("quality_attempts", int(bool(info.get("quality_retry"))))
    max_retries = s.get("quality_max_retries", 1)
    if attempts >= max_retries:
        LOG.info("[quality_retry] skipped | reason=retry_budget_exhausted")
    for index in range(attempts, max_retries):
        value = max(
            s.get("quality_min_crf", 18),
            crf[1] - (index + 1) * s.get("quality_retry_crf_step", 2),
        )
        if value >= info.get("retry_last_crf", crf[1]):
            LOG.info("[quality_retry] skipped | reason=no_lower_crf")
            break
        attempt_keys = ("quality_retry", "quality_attempts", "retry_last_crf",
                        "retry_old_ssim", "retry_old_crf")
        previous_attempt = {k: info[k] for k in attempt_keys if k in info}
        info.update(
            quality_retry=True, quality_attempts=index + 1, retry_last_crf=value
        )
        info.setdefault("retry_old_ssim", info["ssim"])
        info.setdefault("retry_old_crf", crf[1])
        async with temporary_directory(dir=Path(out).parent) as tmp:
            candidate = str(Path(tmp) / Path(out).name)
            args = replace_crf_in_command(cmd, value)
            args[args.index(out)] = candidate
            started = await execute(args, candidate)
            if started is False:
                # The admission callback declined before allocating an
                # encoder. Restore previous attempt counters/quality.
                for key in attempt_keys:
                    if key in previous_attempt:
                        info[key] = previous_attempt[key]
                    else:
                        info.pop(key, None)
                info.setdefault("quality_retry_skipped", "admission")
                LOG.info("[quality_retry] skipped | reason=admission")
                return
            if info.get("retry_cancelled"):
                return
            valid, reason = await sanity(candidate, d, info.get("need_audio"), reference=out)
            if not valid:
                LOG.warning("Quality retry rejected: %s", reason)
                continue
            new = await metrics(
                src, candidate, d, offset, src_crop=info.get("autocrop_filter"),
                src_tonemap=info.get("hdr_tonemap"),
                include_windows=True,
            )
            if new["ssim"] > info["ssim"]:
                await file_io(os.replace, candidate, out)
                invalidate_media_profile(out)
                LOG.info(
                    "Quality retry %s %g → %g, SSIM %.4f → %.4f",
                    crf[0],
                    crf[1],
                    value,
                    info["ssim"],
                    new["ssim"],
                )
                _replace_measured_quality(info, new, crf=value)
            info.update(
                retry_new_ssim=info["ssim"], retry_new_crf=info.get("crf", crf[1])
            )
            if info["ssim"] >= s["quality_ssim_threshold"]:
                break


async def min_ssim_guard(
    src,
    out,
    d,
    info,
    s,
    cmd,
    execute,
    *,
    remuxed: bool = False,
    cancelled: bool = False,
    ram_pct: float | None = None,
) -> dict:
    """Quality Guard (inverse of bloat_guard): retry once at CRF-2.0 (min 16) when SSIM < min_ssim_threshold."""
    from bot.utils.target_size import _extract_numeric_crf, replace_crf_in_command
    from bot.utils.telemetry import read_container_memory

    if remuxed or cancelled or not s.get("quality_guard_enabled"):
        return {"triggered": False, "retried": False, "reason": "disabled"}

    offset = source_trim_offset(info)
    threshold = float(s.get("min_ssim_threshold", 0.93))
    if info.get("ssim") is None:
        _replace_measured_quality(
            info,
            await metrics(
                src,
                out,
                d,
                offset,
                src_crop=info.get("autocrop_filter"),
                src_tonemap=info.get("hdr_tonemap"),
                include_windows=True,
            ),
        )

    initial_ssim = info.get("ssim")
    if initial_ssim is None or float(initial_ssim) >= threshold:
        info["quality_below_threshold"] = False
        return {"triggered": False, "retried": False, "ssim": initial_ssim}

    info["quality_below_threshold"] = True
    LOG.warning(
        "[quality_guard] SSIM %.4f below min_ssim_threshold %.4f for %s",
        float(initial_ssim),
        threshold,
        out,
    )

    if info.get("quality_retry") or info.get("quality_guard_attempted") or info.get("quality_retry_skipped"):
        return {
            "triggered": True,
            "retried": False,
            "reason": "admission" if info.get("quality_retry_skipped") else "already_retried",
            "ssim": float(initial_ssim),
            "below_threshold": True,
        }

    if not src or not await file_io(os.path.isfile, str(src)):
        return {
            "triggered": True,
            "retried": False,
            "reason": "source_missing",
            "ssim": float(initial_ssim),
            "below_threshold": True,
        }

    max_ram = float(s.get("prefetch_max_ram_pct", 80) or 0)
    if max_ram > 0:
        avail_bytes = None
        if ram_pct is not None:
            cur_ram = float(ram_pct)
        else:
            memory = read_container_memory()
            cur_ram = float(memory.get("pressure_pct", memory.get("pct")) or 0.0)
            avail_bytes = memory.get("available_bytes")
            if avail_bytes is None:
                avail_bytes = memory.get("free_bytes")
        low_avail = avail_bytes is not None and int(avail_bytes) < (256 << 20)
        if cur_ram >= max_ram or low_avail:
            LOG.warning(
                "[quality_guard] Skipping retry due to high container RAM (%.1f%% >= %.1f%%, avail=%s MiB)",
                cur_ram,
                max_ram,
                round(int(avail_bytes) / (1024 * 1024), 1) if avail_bytes is not None else "?",
            )
            return {
                "triggered": True,
                "retried": False,
                "reason": "high_ram",
                "ssim": float(initial_ssim),
                "below_threshold": True,
            }

    if (
        not isinstance(cmd, list)
        or out not in cmd
        or "-pass" in cmd
        or "-b:v" in cmd
    ):
        return {
            "triggered": True,
            "retried": False,
            "reason": "unsupported_cmd",
            "ssim": float(initial_ssim),
            "below_threshold": True,
        }

    crf = _extract_numeric_crf(cmd)
    if (
        not crf
        or crf[0] not in ("-crf", "-qp", "-cq")
        or sum(cmd.count(k) for k in ("-crf", "-qp", "-cq")) != 1
    ):
        return {
            "triggered": True,
            "retried": False,
            "reason": "no_single_crf",
            "ssim": float(initial_ssim),
            "below_threshold": True,
        }

    old_crf = float(crf[1])
    new_crf_val = max(16.0, old_crf - 2.0)
    if new_crf_val >= old_crf:
        return {
            "triggered": True,
            "retried": False,
            "reason": "crf_at_floor",
            "ssim": float(initial_ssim),
            "below_threshold": True,
        }
    new_crf = int(new_crf_val) if float(new_crf_val).is_integer() else round(new_crf_val, 1)

    info["quality_guard_attempted"] = True
    info.setdefault("retry_old_ssim", float(initial_ssim))
    info.setdefault("retry_old_crf", crf[1])

    kept_retry = False
    async with temporary_directory(dir=Path(out).parent) as tmp:
        candidate = str(Path(tmp) / Path(out).name)
        args = replace_crf_in_command(cmd, new_crf)
        args[args.index(out)] = candidate
        started = await execute(args, candidate)
        if started is False:
            info.setdefault("quality_retry_skipped", "admission")
            return {
                "triggered": True, "retried": False, "reason": "admission",
                "ssim": float(initial_ssim), "below_threshold": True,
            }
        if info.get("retry_cancelled"):
            return {"triggered": True, "retried": True, "cancelled": True}
        valid, reason = await sanity(candidate, d, info.get("need_audio"), reference=out)
        if not valid:
            LOG.warning("Quality guard retry rejected: %s", reason)
        if valid:
            info["quality_retry"] = True
            info["quality_attempts"] = int(info.get("quality_attempts") or 0) + 1
            info["retry_last_crf"] = new_crf
            new_m = await metrics(
                src,
                candidate,
                d,
                offset,
                src_crop=info.get("autocrop_filter"),
                src_tonemap=info.get("hdr_tonemap"),
                include_windows=True,
            )
            if float(new_m["ssim"]) > float(initial_ssim):
                await file_io(os.replace, candidate, out)
                invalidate_media_profile(out)
                LOG.info(
                    "[quality_guard] Kept retry %s %g -> %g (SSIM %.4f -> %.4f)",
                    crf[0],
                    old_crf,
                    new_crf,
                    float(initial_ssim),
                    float(new_m["ssim"]),
                )
                _replace_measured_quality(info, new_m, crf=new_crf)
                kept_retry = True
            else:
                LOG.info(
                    "[quality_guard] Retained original output (retry SSIM %.4f <= %.4f)",
                    float(new_m["ssim"]),
                    float(initial_ssim),
                )

    final_ssim = float(info["ssim"])
    info["retry_new_ssim"] = final_ssim
    info["retry_new_crf"] = info.get("crf", crf[1])
    info["quality_below_threshold"] = bool(final_ssim < threshold)
    return {
        "triggered": True,
        "retried": True,
        "kept_retry": kept_retry,
        "ssim": final_ssim,
        "below_threshold": info["quality_below_threshold"],
    }


async def send_strip(
    client,
    requester,
    owners,
    channel,
    path,
    *,
    caption="",
    spoiler=False,
    dm=True,
    as_document=False,
):
    try:
        from wzgram.enums import ParseMode
    except ImportError:
        from pyrogram.enums import ParseMode

    use_doc = bool(as_document and hasattr(client, "send_document"))
    sender_fn = client.send_document if use_doc else client.send_photo
    options = {"caption": caption, "parse_mode": ParseMode.HTML}
    if not use_doc:
        options["has_spoiler"] = spoiler
    try:
        params = inspect.signature(sender_fn).parameters
    except (TypeError, ValueError):
        params = None
    if params is not None and not any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
    ):
        options = {k: v for k, v in options.items() if k in params}

    async def send(recipient):
        await asyncio.wait_for(sender_fn(recipient, str(path), **options), 10)

    sent = None
    if dm:
        for recipient in dict.fromkeys([requester, *owners]):
            try:
                if recipient and int(recipient) > 0:
                    await send(int(recipient))
                    sent = int(recipient)
                    break
            except Exception as exc:  # noqa: BLE001 - optional Telegram delivery must not abort upload
                LOG.warning("Diff DM failed: %s", exc)
    if channel and str(channel) != str(sent):
        try:
            await send(channel)
        except Exception as exc:  # noqa: BLE001 - optional Telegram delivery must not abort upload
            LOG.warning("Diff log failed: %s", exc)


async def deliver_compare_sheet(src, out, info, client, requester, settings):
    """Deliver an automatic comparison using existing measurements, when available."""
    from .compare_utils import format_compare_caption_html, run_quality_comparison
    from .os_utils import prepare_hd_photo

    if not requester or int(requester) <= 0:
        return
    async with temporary_directory(prefix="compare_", dir="temp") as directory:
        result = await run_quality_comparison(
            src, out, directory, source_trim=source_trim_offset(info),
            measure=False, existing_metrics=info,
        )
        path = result["png_path"]
        if path:
            mode = settings.get("hd_photo_mode", "hd")
            photo = await file_io(prepare_hd_photo, path, mode=mode) if mode != "document" else None
            await send_strip(
                client, requester, (), None, photo or path,
                caption=format_compare_caption_html(result), as_document=not photo,
                spoiler=bool(info.get("spoiler", True)),
            )


async def visual(src, out, d, info, client, requester, conf, s):
    from PIL import Image, ImageDraw

    async with temporary_directory() as tmp:
        width = 480 if s.get("visual_diff_hd") else 320
        height = width * 9 // 16
        count = s.get("visual_diff_frames", 3)
        # Pick the earlier middle sample on a tie, without an extra FFmpeg pass.
        preview_row = (count - 1) // 2
        midpoint = []
        missing_rows = set()
        profiles = await asyncio.gather(probe_media_profile(src), probe_media_profile(out))
        source_offset = source_trim_offset(info)
        source_start, output_start, visible_duration = _comparison_window(*profiles, d, source_offset)
        with ExitStack() as resources:
            canvas = Image.new(
                "RGB", ((width + 6) * 2, 68 + (height + 12) * count), "#10151b"
            )
            resources.callback(canvas.close)
            draw = ImageDraw.Draw(canvas)
            for col, (path, p, start) in enumerate(zip((src, out), profiles, (source_start, output_start))):
                x = col * (width + 6) + 3
                label = "Source" if not col else "Encoded"
                draw.text(
                    (x, 5),
                    f"{label} {p['width']}x{p['height']}  {p['size_bytes'] / 1e6:.1f} MB  {p['bitrate_bps'] / 1000:.0f} kb/s",
                )
                for row in range(count):
                    if row in missing_rows:
                        continue
                    f = 0.5 if count <= 1 else 0.15 + 0.70 * row / (count - 1)
                    t = start + visible_duration * f
                    try:
                        image = await frame(path, t, Path(tmp) / f"{col}-{row}.png", width)
                    except FrameUnavailable:
                        # An empty but successful FFmpeg seek can happen with
                        # sparse pictures or inaccurate duration metadata.
                        # Never substitute a different timestamp or show a
                        # one-sided comparison as if the pair were aligned.
                        missing_rows.add(row)
                        y = 32 + row * (height + 12)
                        draw.rectangle((3, y, canvas.width - 4, y + height + 11), fill="#10151b")
                        for side, origin in enumerate((source_start, output_start)):
                            draw.text((side * (width + 6) + 3, y),
                                      f"Unavailable at {origin + visible_duration * f:.1f}s")
                        continue
                    try:
                        if row == preview_row and getattr(conf, "WEB_DASHBOARD_ENABLED", False):
                            saved_frame = image.copy()
                            resources.callback(saved_frame.close)
                            midpoint.append(saved_frame)
                        image.thumbnail((width, height))
                        canvas.paste(
                            image, (x + (width - image.width) // 2, 32 + row * (height + 12))
                        )
                        draw.text((x, 32 + row * (height + 12)), f"{t:.1f}s")
                    finally:
                        image.close()
            if len(missing_rows) == count:
                LOG.warning("Visual diff skipped: no matched frame pairs")
                return
            if missing_rows:
                LOG.info("Visual diff: %d/%d matched frame pairs", count - len(missing_rows), count)
            if len(midpoint) == 2 and preview_row not in missing_rows:
                from bot.web.media import save_midpoint

                await save_midpoint(src, out, d, midpoint, source_offset=source_offset)
            savings = 100 * (1 - (await file_io(os.stat, out)).st_size / max(1, (await file_io(os.stat, src)).st_size))
            draw.text(
                (5, canvas.height - 29),
                f"Savings {savings:.1f}%   SSIM {info.get('ssim', '-')}",
            )
            from bot.utils.os_utils import get_hd_photo_mode, prepare_hd_canvas

            photo_mode = str(s.get("hd_photo_mode") or get_hd_photo_mode()).strip().lower()
            if photo_mode not in ("off", "hd", "document"):
                photo_mode = "hd"
            def _save_canvas():
                if photo_mode == "document":
                    out_p = Path(tmp) / "comparison.png"
                    canvas.save(out_p, "PNG", optimize=True)
                    return out_p
                out_p = Path(tmp) / "comparison.jpg"
                prepared = prepare_hd_canvas(canvas, str(out_p), mode=photo_mode)
                if not prepared:
                    canvas.save(out_p, quality=92 if photo_mode == "hd" else 82)
                return out_p

            # Pillow writes inside the owned temporary directory; cancellation
            # must wait for the writer before temporary_directory tears it down.
            result = await file_io(_save_canvas)
        a, b = profiles
        category = info.get("category") or "general"
        preset = info.get("preset") or "current"
        caption = (
            f"<b>{escape(str(info.get('title') or Path(src).name)[:150])}</b>\n"
            f"Preset {escape(str(preset)[:64])} · {escape(category)}\n"
            f"{a['size_bytes'] / 1e6:.1f} → {b['size_bytes'] / 1e6:.1f} MB ({savings:.1f}% saved)\n"
            f"Bitrate {(b['bitrate_bps'] - a['bitrate_bps']) / 1000:+.0f} kb/s"
        )
        if missing_rows:
            caption += f"\n{count - len(missing_rows)}/{count} frame pairs available"
        for key in ("ssim", "psnr"):
            if info.get(key) is not None:
                caption += f" · {key.upper()} {info[key]}"
        mode = s.get("visual_diff_spoiler", "nsfw_only")
        spoiler = bool(
            info.get("spoiler")
            or s.get("spoiler_mode")
            or getattr(conf, "UVS", False)
            or mode == "always"
            or (mode == "nsfw_only" and category == "nsfw")
        )
        delivery = s.get("visual_diff_delivery", "dm_only")
        if delivery == "dm_only" and s.get("visual_diff_log_channel"):
            delivery = "both"
        channel = getattr(conf, "LOG_CHANNEL", None) if delivery != "dm_only" else None
        if delivery == "log_only" and not channel:
            LOG.warning("Visual diff skipped, no log channel configured")
            return
        await send_strip(
            client,
            requester,
            str(conf.OWNER).split(),
            channel,
            result,
            caption=caption,
            spoiler=spoiler,
            dm=delivery != "log_only",
            as_document=(photo_mode == "document"),
        )
