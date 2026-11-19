"""Smart target-size encoding (`-target tg2g` / `-target 500M`) via fast 2-point CRF secant probe."""

from __future__ import annotations

import asyncio
import math
import os
import re
import shlex
import shutil
import uuid
from typing import Any, Optional

from bot import LOGS
from bot.utils.bot_utils import hbs
from bot.utils.media_profile import probe_media_profile
from bot.utils.sample_utils import (
    extract_base_encoder_settings,
    run_subprocess_exec,
)

_SIZE_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*(k|kb|kib|m|mb|mib|g|gb|gib)?$", re.IGNORECASE)
TG_2G_TARGET_BYTES = 1920 * 1024 * 1024  # 1920 MiB safe ceiling under 2000 MiB bot limit
MIN_TARGET_BYTES = 5 * 1024 * 1024


def parse_target_size_spec(spec: Any) -> tuple[int, str]:
    """Parse `-target` argument (e.g. `tg2g`, `500M`, `1.4G`) into `(bytes, label)`."""
    raw = str(spec or "").strip()
    if not raw:
        raise ValueError("Target size cannot be empty (e.g. `-target tg2g` or `-target 500M`).")
    low = raw.lower()
    if low in ("tg2g", "tg", "telegram", "2g_tg"):
        return TG_2G_TARGET_BYTES, "1.88 GiB (tg2g)"

    m = _SIZE_RE.match(low)
    if not m:
        raise ValueError(f"Invalid target size {raw!r}. Use e.g. `tg2g`, `500M`, or `1.4G`.")
    val = float(m.group(1))
    unit = (m.group(2) or "m").lower()
    if unit.startswith("g"):
        total = int(round(val * 1024 * 1024 * 1024))
    elif unit.startswith("k"):
        total = int(round(val * 1024))
    else:
        total = int(round(val * 1024 * 1024))

    if total < MIN_TARGET_BYTES:
        raise ValueError("Target size must be at least 5 MB.")
    return total, hbs(total)


def compute_secant_crf(
    crf1: float,
    bytes1: int,
    crf2: float,
    bytes2: int,
    target_bytes: int,
    *,
    min_crf: float = 14.0,
    max_crf: float = 42.0,
) -> tuple[float, int]:
    """Log-linear 2-point secant CRF estimator: log(size) ≈ a - b * crf."""
    b1 = max(1.0, float(bytes1))
    b2 = max(1.0, float(bytes2))
    bt = max(1.0, float(target_bytes))
    c1, c2 = float(crf1), float(crf2)

    if abs(c2 - c1) < 1e-6 or abs(math.log(b2) - math.log(b1)) < 1e-6:
        mid = max(min_crf, min(max_crf, (c1 + c2) * 0.5))
        return round(mid, 1), int(round((b1 + b2) * 0.5))

    # slope m = d(ln(bytes)) / d(crf)  (typically negative: higher CRF => smaller file)
    slope = (math.log(b2) - math.log(b1)) / (c2 - c1)
    if slope >= -1e-4:
        # Degenerate non-decreasing sample: pick whichever point is closer
        chosen = c1 if abs(b1 - bt) <= abs(b2 - bt) else c2
        est = b1 if chosen == c1 else b2
        return round(max(min_crf, min(max_crf, chosen)), 1), int(round(est))

    raw_crf = c1 + (math.log(bt) - math.log(b1)) / slope
    clamped_crf = max(min_crf, min(max_crf, raw_crf))
    est_bytes = math.exp(math.log(b1) + slope * (clamped_crf - c1))
    return round(clamped_crf, 1), int(round(est_bytes))


def _estimate_audio_bytes(template: str, duration: float, meta: dict[str, Any]) -> int:
    """Estimate output audio + subtitle footprint in bytes for target-size budgeting."""
    if not meta.get("has_audio") or duration <= 0:
        return 0
    try:
        tokens = shlex.split(str(template or ""), posix=True)
    except ValueError:
        tokens = str(template or "").split()

    if "-an" in tokens:
        return 0

    audio_bps = 0.0
    for i, tok in enumerate(tokens):
        low = tok.lower()
        nxt = tokens[i + 1] if i + 1 < len(tokens) else None
        if low in ("-b:a", "-ab") and nxt:
            m = re.match(r"^(\d+(?:\.\d+)?)\s*([km])?$", nxt.lower())
            if m:
                val = float(m.group(1))
                unit = m.group(2) or ""
                audio_bps = val * (1_000_000.0 if unit == "m" else (1000.0 if unit == "k" else 1.0))
                break
        if low in ("-c:a", "-acodec") and nxt and nxt.lower() == "copy":
            for a_st in meta.get("audio_streams") or []:
                try:
                    audio_bps += float(a_st.get("bit_rate") or 0)
                except (TypeError, ValueError):
                    pass
            if audio_bps <= 0:
                audio_bps = 192_000.0
            break

    if audio_bps <= 0:
        audio_bps = 128_000.0
    return int(round((audio_bps * duration) / 8.0))


def _detect_crf_bounds(enc_args: list[str]) -> tuple[float, float, float, float]:
    """Return `(probe_crf_1, probe_crf_2, min_crf, max_crf)` tuned to the active video codec."""
    joined = " ".join(str(x).lower() for x in enc_args)
    if "svtav1" in joined or "libaom" in joined or "av1" in joined:
        return 28.0, 38.0, 18.0, 52.0
    if "nvenc" in joined or "vaapi" in joined or "qsv" in joined:
        return 23.0, 30.0, 16.0, 42.0
    return 22.0, 28.0, 14.0, 38.0


def _build_probe_video_args(settings: dict[str, Any]) -> tuple[list[str], str]:
    args = ["-c:v", str(settings.get("vcodec") or "libx265")]
    if settings.get("preset"):
        args.extend(["-preset", str(settings["preset"])])
    if settings.get("pix_fmt"):
        args.extend(["-pix_fmt", str(settings["pix_fmt"])])
    if settings.get("vf"):
        args.extend(["-vf", str(settings["vf"])])
    args.extend(settings.get("extra_v_args") or [])
    rc_flag = str(settings.get("rc_flag") or "-crf")
    return args, rc_flag


async def _run_probe_slices(
    src_path: str,
    enc_args: list[str],
    rc_flag: str,
    slices: list[tuple[float, float]],
    crf_val: float,
    work_dir: str,
    tag: str,
    timeout_per_slice: float = 25.0,
) -> int:
    """Encode distributed short slices at `crf_val` and return total video bytes."""
    total_bytes = 0
    for idx, (st_s, dur_s) in enumerate(slices):
        out_p = os.path.join(work_dir, f"probe_{tag}_{idx}.mkv")
        argv = [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-ss",
            f"{st_s:.3f}",
            "-i",
            str(src_path),
            "-t",
            f"{dur_s:.3f}",
            "-map",
            "0:v:0",
            "-an",
            "-sn",
            "-dn",
            *enc_args,
            rc_flag,
            str(int(round(crf_val))),
            out_p,
        ]
        rc, _, err = await run_subprocess_exec(argv, timeout=timeout_per_slice)
        if rc != 0 or not os.path.isfile(out_p):
            raise RuntimeError(f"CRF probe slice {idx} failed (rc={rc}): {err[-180:]}")
        total_bytes += os.path.getsize(out_p)
    return total_bytes


async def estimate_crf_for_target_size(
    src_path: str,
    ffmpeg_template: str,
    target_bytes: int,
    duration: float,
    work_dir: str,
    *,
    meta: Optional[dict[str, Any]] = None,
    timeout_s: float = 90.0,
) -> tuple[float, int, str]:
    """Run a fast 2-point CRF secant probe and return `(chosen_crf, est_total_bytes, note)`."""
    if duration <= 0:
        profile = meta or await probe_media_profile(src_path)
        duration = float(profile.get("duration") or 0.0)
    else:
        profile = meta or await probe_media_profile(src_path)

    if duration <= 0:
        raise ValueError("Cannot run target-size CRF probe without known media duration.")

    audio_bytes = _estimate_audio_bytes(ffmpeg_template, duration, profile)
    container_overhead = int(target_bytes * 0.02)
    video_budget = max(int(target_bytes * 0.35), int(target_bytes - audio_bytes - container_overhead))

    settings = extract_base_encoder_settings(ffmpeg_template)
    enc_args, rc_flag = _build_probe_video_args(settings)
    crf1, crf2, min_crf, max_crf = _detect_crf_bounds(enc_args)

    if duration <= 20.0:
        slice_dur = max(2.0, min(6.0, duration * 0.5))
        slices = [(max(0.0, (duration - slice_dur) * 0.5), slice_dur)]
    else:
        slice_dur = 4.0
        slices = [
            (duration * 0.18, slice_dur),
            (duration * 0.50, slice_dur),
            (duration * 0.80, slice_dur),
        ]
    sampled_total_s = sum(d for _, d in slices)
    scale_factor = duration / max(0.5, sampled_total_s)

    probe_dir = os.path.join(work_dir, f"tsize_{uuid.uuid4().hex[:8]}")
    os.makedirs(probe_dir, exist_ok=True)
    try:
        async def _probe_pair():
            b1_slice = await _run_probe_slices(src_path, enc_args, rc_flag, slices, crf1, probe_dir, "c1")
            b2_slice = await _run_probe_slices(src_path, enc_args, rc_flag, slices, crf2, probe_dir, "c2")
            return b1_slice, b2_slice

        b1_s, b2_s = await asyncio.wait_for(_probe_pair(), timeout=timeout_s)
        full_v1 = int(round(b1_s * scale_factor))
        full_v2 = int(round(b2_s * scale_factor))
        chosen_crf, est_video = compute_secant_crf(
            crf1, full_v1, crf2, full_v2, video_budget, min_crf=min_crf, max_crf=max_crf
        )
        est_total = int(est_video + audio_bytes + container_overhead)
        note = (
            f"Target {hbs(target_bytes)} → CRF {chosen_crf:g} "
            f"(est. {hbs(est_total)}; probes CRF {int(crf1)}={hbs(full_v1)}, CRF {int(crf2)}={hbs(full_v2)})"
        )
        LOGS.info(f"[target_size] {note}")
        return chosen_crf, est_total, note
    finally:
        shutil.rmtree(probe_dir, ignore_errors=True)
