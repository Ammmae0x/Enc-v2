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


def _parse_bps_token(raw: str) -> float:
    m = re.match(r"^(\d+(?:\.\d+)?)\s*([km])?$", str(raw or "").strip().lower())
    if not m:
        return 0.0
    val = float(m.group(1))
    unit = m.group(2) or ""
    return val * (1_000_000.0 if unit == "m" else (1000.0 if unit == "k" else 1.0))


def _estimate_audio_bytes(template: str, duration: float, meta: dict[str, Any]) -> int:
    """Estimate output audio + subtitle footprint in bytes for multi-track target-size budgeting."""
    if not meta.get("has_audio") or duration <= 0:
        return 0
    from bot.workers.encoders.encode import sanitize_ffmpeg_template

    cleaned = sanitize_ffmpeg_template(template)
    try:
        tokens = shlex.split(cleaned, posix=True)
    except ValueError:
        tokens = cleaned.split()

    if any(t.lower() == "-an" for t in tokens):
        return 0

    audio_streams = list(meta.get("audio_streams") or [])
    n_src_audio = max(1, len(audio_streams))

    abs_to_rel_audio: dict[int, int] = {}
    for rel_i, st in enumerate(audio_streams):
        if isinstance(st, dict) and st.get("index") is not None:
            try:
                abs_to_rel_audio[int(st["index"])] = rel_i
            except (TypeError, ValueError):
                pass
    if not abs_to_rel_audio and isinstance(meta.get("streams"), list):
        rel_cnt = 0
        for st in meta["streams"]:
            if isinstance(st, dict) and str(st.get("codec_type") or "").lower() == "audio":
                if st.get("index") is not None:
                    try:
                        abs_to_rel_audio[int(st["index"])] = rel_cnt
                    except (TypeError, ValueError):
                        pass
                rel_cnt += 1

    # Determine which audio tracks the template maps (supports 0, 0:a, 0:a:<rel>, 0:<abs>, and negative -0:...)
    mapped_audio_indices: list[int] = []
    excluded_audio_indices: set[int] = set()
    saw_map = False
    map_all_audio = False
    for i, tok in enumerate(tokens):
        low = tok.lower()
        spec_raw: Optional[str] = None
        if low == "-map" and i + 1 < len(tokens):
            spec_raw = tokens[i + 1]
        elif low.startswith("-map="):
            spec_raw = tok.split("=", 1)[1]
        if spec_raw is None:
            continue

        saw_map = True
        spec = spec_raw.strip().rstrip("?")
        is_neg = spec.startswith("-")
        if is_neg:
            spec = spec[1:]

        if spec in ("0", "0:a"):
            if is_neg:
                map_all_audio = False
                mapped_audio_indices.clear()
            else:
                map_all_audio = True
        elif spec.startswith("0:a:"):
            try:
                idx_a = int(spec.split(":")[2])
                if 0 <= idx_a < n_src_audio:
                    if is_neg:
                        excluded_audio_indices.add(idx_a)
                    elif idx_a not in mapped_audio_indices:
                        mapped_audio_indices.append(idx_a)
            except (ValueError, IndexError):
                pass
        else:
            m_abs = re.fullmatch(r"0:(\d+)", spec)
            if m_abs:
                abs_idx = int(m_abs.group(1))
                if abs_idx in abs_to_rel_audio:
                    rel_a = abs_to_rel_audio[abs_idx]
                    if is_neg:
                        excluded_audio_indices.add(rel_a)
                    elif rel_a not in mapped_audio_indices:
                        mapped_audio_indices.append(rel_a)

    if map_all_audio or not saw_map:
        mapped_audio_indices = [idx for idx in range(n_src_audio) if idx not in excluded_audio_indices]
    else:
        mapped_audio_indices = [idx for idx in mapped_audio_indices if idx not in excluded_audio_indices]
        if not mapped_audio_indices:
            # Explicit -map flags with no audio mapped -> 0 audio bytes
            return 0

    global_abps = 0.0
    per_stream_abps: dict[int, float] = {}
    is_audio_copy = False
    for i, tok in enumerate(tokens):
        low = tok.lower()
        nxt = tokens[i + 1] if i + 1 < len(tokens) else None
        if not nxt:
            continue
        if low in ("-b:a", "-ab"):
            parsed = _parse_bps_token(nxt)
            if parsed > 0:
                global_abps = parsed
        elif low.startswith("-b:a:"):
            try:
                s_idx = int(low.split(":")[2])
                parsed = _parse_bps_token(nxt)
                if parsed > 0:
                    per_stream_abps[s_idx] = parsed
            except (ValueError, IndexError):
                pass
        elif low in ("-c:a", "-acodec") and nxt.lower() == "copy":
            is_audio_copy = True

    total_bps = 0.0
    for out_i, src_i in enumerate(mapped_audio_indices):
        st = audio_streams[src_i] if src_i < len(audio_streams) and isinstance(audio_streams[src_i], dict) else {}
        if is_audio_copy:
            try:
                st_bps = float(st.get("bit_rate") or 0)
            except (TypeError, ValueError):
                st_bps = 0.0
            if st_bps <= 0:
                ch = int(st.get("channels") or 2)
                st_bps = 384_000.0 if ch >= 6 else 192_000.0
            total_bps += st_bps
        elif out_i in per_stream_abps:
            total_bps += per_stream_abps[out_i]
        elif global_abps > 0:
            total_bps += global_abps
        else:
            ch = int(st.get("channels") or 2)
            total_bps += 192_000.0 if ch >= 6 else 128_000.0

    return int(round((total_bps * duration) / 8.0))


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
    raw_video_budget = int(target_bytes - audio_bytes - container_overhead)
    audio_exceeds_budget = raw_video_budget <= 0
    video_budget = max(1, raw_video_budget)

    settings = extract_base_encoder_settings(ffmpeg_template)
    if str(settings.get("vcodec") or "").lower() == "copy":
        raise ValueError("Cannot run target-size CRF probe when video codec is set to 'copy'.")
    enc_args, rc_flag = _build_probe_video_args(settings)
    crf1, crf2, min_crf, max_crf = _detect_crf_bounds(enc_args)

    if duration <= 20.0:
        slice_dur = min(duration, max(1.0, min(6.0, duration * 0.5)))
        slices = [(max(0.0, (duration - slice_dur) * 0.5), slice_dur)]
    else:
        slice_dur = 4.0
        slices = [
            (duration * 0.18, slice_dur),
            (duration * 0.50, slice_dur),
            (duration * 0.80, slice_dur),
        ]
    sampled_total_s = sum(d for _, d in slices)
    scale_factor = max(1.0, duration / max(0.5, sampled_total_s))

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
        warn_suffix = ""
        if audio_exceeds_budget:
            chosen_crf = round(max_crf, 1)
            LOGS.warning(
                "[target_size] Audio + overhead (%s) exceeds target (%s); clamping to max CRF %g",
                hbs(audio_bytes + container_overhead),
                hbs(target_bytes),
                chosen_crf,
            )
            warn_suffix = "; ⚠️ audio exceeds target budget (clamped to max CRF)"
        est_total = int(est_video + audio_bytes + container_overhead)
        note = (
            f"Target {hbs(target_bytes)} → CRF {chosen_crf:g} "
            f"(est. {hbs(est_total)}; probes CRF {int(crf1)}={hbs(full_v1)}, CRF {int(crf2)}={hbs(full_v2)})"
            f"{warn_suffix}"
        )
        LOGS.info(f"[target_size] {note}")
        return chosen_crf, est_total, note
    finally:
        shutil.rmtree(probe_dir, ignore_errors=True)
