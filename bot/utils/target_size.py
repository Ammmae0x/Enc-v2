"""Smart target-size encoding (`-target tg2g` / `-target 500M`) via fast 2-point CRF secant probe."""

from __future__ import annotations

from bot.utils.file_io import file_io, temporary_directory
import asyncio
import math
import os
import re
import shlex
from typing import Any

from bot import LOGS
from bot.utils.bot_utils import hbs
from bot.utils.media_profile import probe_media_profile, visual_track_duration, visual_track_start_offset
from bot.utils.svt_rate_control import rewrite_svt_nested_crf, svt_nested_crf
from bot.utils.sample_utils import (
    build_crf_updated_template,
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
        scaled = val * 1024 * 1024 * 1024
    elif unit.startswith("k"):
        scaled = val * 1024
    else:
        scaled = val * 1024 * 1024

    if not math.isfinite(scaled):
        raise ValueError("Target size must be finite and not too large.")
    total = int(round(scaled))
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
    crf_step: float | None = None,
) -> tuple[float, int]:
    """Log-linear size model with optional explicit encoder quality steps.

    For a measured discrete encoder range, choose the next supported
    value (toward the size budget) and project at that applied value.
    Keep the historical continuous projection for other callers.
    """
    b1 = max(1.0, float(bytes1))
    b2 = max(1.0, float(bytes2))
    bt = max(1.0, float(target_bytes))
    c1, c2 = float(crf1), float(crf2)
    if crf_step is not None and (not math.isfinite(crf_step) or crf_step <= 0):
        raise ValueError("CRF step must be positive and finite")

    def applied(value: float) -> float:
        value = max(min_crf, min(max_crf, value))
        if crf_step is None:
            return round(value, 1)
        return max(min_crf, min(max_crf, math.ceil(value / crf_step - 1e-9) * crf_step))

    if abs(c2 - c1) < 1e-6 or abs(math.log(b2) - math.log(b1)) < 1e-6:
        mid = max(min_crf, min(max_crf, (c1 + c2) * 0.5))
        return applied(mid), int(round((b1 + b2) * 0.5))

    # slope m = d(ln(bytes)) / d(crf)  (typically negative: higher CRF => smaller file)
    slope = (math.log(b2) - math.log(b1)) / (c2 - c1)
    if slope >= -1e-4:
        # Degenerate non-decreasing sample: pick whichever point is closer
        chosen = c1 if abs(b1 - bt) <= abs(b2 - bt) else c2
        est = b1 if chosen == c1 else b2
        return applied(chosen), int(round(est))

    raw_crf = c1 + (math.log(bt) - math.log(b1)) / slope
    clamped_crf = max(min_crf, min(max_crf, raw_crf))
    chosen_crf = applied(clamped_crf)
    estimate_at = chosen_crf if crf_step is not None else clamped_crf
    est_bytes = math.exp(math.log(b1) + slope * (estimate_at - c1))
    return chosen_crf, int(round(est_bytes))


def _parse_bps_token(raw: str) -> float:
    m = re.match(r"^(\d+(?:\.\d+)?)\s*([km])?$", str(raw or "").strip().lower())
    if not m:
        return 0.0
    val = float(m.group(1))
    unit = m.group(2) or ""
    return val * (1_000_000.0 if unit == "m" else (1000.0 if unit == "k" else 1.0))


def _audio_channels(stream: dict[str, Any], default: int = 0) -> int:
    raw = stream.get("channels")
    if isinstance(raw, bool):
        return default
    try:
        return max(0, int(float(raw)))
    except (TypeError, ValueError, OverflowError):
        return default


def _auto_audio_index(audio_streams: list[dict[str, Any]]) -> int:
    def score(index: int) -> tuple[bool, int]:
        stream = audio_streams[index]
        if not isinstance(stream, dict):
            return False, 0
        disposition = stream.get("disposition")
        is_default = isinstance(disposition, dict) and disposition.get("default") in (True, "1")
        return is_default, _audio_channels(stream)

    # The first stream wins equal scores. A default stream outranks channel count.
    return max(range(len(audio_streams)), key=score, default=0)


def _estimate_audio_bytes(template: str, duration: float, meta: dict[str, Any]) -> int:
    """Estimate output audio bytes for the target-size budget."""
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

    audio_streams = list(meta.get("audio_streams") or meta.get("audio_tracks") or [
        stream for stream in (meta.get("streams") or [])
        if isinstance(stream, dict) and stream.get("codec_type") == "audio"
    ])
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

    # FFmpeg applies maps in order. Negative maps remove existing matches,
    # while later positive maps can re-add them or duplicate an output track.
    mapped_audio_indices: list[int] = []
    saw_map = False
    for i, tok in enumerate(tokens):
        low = tok.lower()
        spec_raw: str | None = None
        if low == "-map" and i + 1 < len(tokens):
            spec_raw = tokens[i + 1]
        elif low.startswith("-map="):
            spec_raw = tok.split("=", 1)[1]
        if spec_raw is None:
            continue

        saw_map = True
        spec = spec_raw.strip().rstrip("?")
        is_neg = spec.startswith("-")
        spec = spec.removeprefix("-")

        if spec in ("0", "0:a"):
            matching = list(range(n_src_audio))
        elif (rel := re.fullmatch(r"0:a:(\d+)", spec)) is not None:
            idx_a = int(rel.group(1))
            matching = [idx_a] if idx_a < n_src_audio else []
        elif (absolute := re.fullmatch(r"0:(\d+)", spec)) is not None:
            idx_a = abs_to_rel_audio.get(int(absolute.group(1)))
            matching = [idx_a] if idx_a is not None else []
        else:
            continue

        if is_neg:
            removed = set(matching)
            mapped_audio_indices = [idx for idx in mapped_audio_indices if idx not in removed]
        else:
            mapped_audio_indices.extend(matching)

    if not saw_map:
        options = [token.lower().split("=", 1)[0] for token in tokens]
        simple_auto = options.count("-i") == 1 and not any(
            option in ("-filter_complex", "-filter_complex_script", "-lavfi", "-discard")
            or option.startswith("-discard:") for option in options
        )
        mapped_audio_indices = [_auto_audio_index(audio_streams)] if simple_auto else list(range(n_src_audio))
    elif not mapped_audio_indices:
        return 0

    # For each output stream, FFmpeg uses the last matching codec/bitrate option.
    track_count = len(mapped_audio_indices)
    copy_audio = [False] * track_count
    audio_bps = [0.0] * track_count
    for i, tok in enumerate(tokens[:-1]):
        low = tok.lower()
        value = tokens[i + 1]
        if low in ("-b:a", "-ab"):
            parsed = _parse_bps_token(value)
            if parsed > 0:
                audio_bps = [parsed] * track_count
        elif low in ("-c", "-codec", "-c:a", "-codec:a", "-acodec"):
            copy_audio = [value.lower() == "copy"] * track_count
        elif (rate := re.fullmatch(r"-b:a:(\d+)", low)) is not None:
            idx = int(rate.group(1))
            parsed = _parse_bps_token(value)
            if idx < track_count and parsed > 0:
                audio_bps[idx] = parsed
        elif (codec := re.fullmatch(r"-(?:c|codec):a:(\d+)", low)) is not None:
            idx = int(codec.group(1))
            if idx < track_count:
                copy_audio[idx] = value.lower() == "copy"

    total_bps = 0.0
    for out_i, src_i in enumerate(mapped_audio_indices):
        st = audio_streams[src_i] if src_i < len(audio_streams) and isinstance(audio_streams[src_i], dict) else {}
        ch = _audio_channels(st, default=2)
        if copy_audio[out_i]:
            try:
                st_bps = float(st.get("bit_rate") or 0)
            except (TypeError, ValueError):
                st_bps = 0.0
            if st_bps <= 0:
                st_bps = 384_000.0 if ch >= 6 else 192_000.0
            total_bps += st_bps
        elif audio_bps[out_i] > 0:
            total_bps += audio_bps[out_i]
        else:
            total_bps += 192_000.0 if ch >= 6 else 128_000.0

    return int(round((total_bps * duration) / 8.0))


def _extract_vcodec_token(args: list[str]) -> str:
    from bot.utils.video_filters import _detect_cmd_video_target

    # Ignore input decoder flags; the last matching output codec is
    # authoritative, including a final generic copy override.
    return _detect_cmd_video_target(args)[0]


def _detect_crf_bounds(enc_args: list[str]) -> tuple[float, float, float, float]:
    """Return `(probe_crf_1, probe_crf_2, min_crf, max_crf)` tuned to the active video codec."""
    vcodec = _extract_vcodec_token(enc_args)
    if "svtav1" in vcodec or "libaom" in vcodec or "av1" in vcodec:
        return 28.0, 38.0, 18.0, 52.0
    if "nvenc" in vcodec or "vaapi" in vcodec or "qsv" in vcodec:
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
    from bot.config import _bot, conf
    from bot.utils.os_utils import _helper_ffmpeg_threads
    from bot.utils.probe_memory import run_watched_probe
    from bot.utils.telemetry import (
        read_container_memory, read_container_vcpus, require_encode_probe_headroom,
    )
    from bot.workers.encoders.encode import apply_cgroup_tune, apply_ffmpeg_nice_args

    ht = str(_helper_ffmpeg_threads())
    # A decoder-side -threads is not an output encoder or filter limit.
    # In small containers the disposable CRF encodes must use the same
    # resource policy as the final encode, rather than host-sized pools.
    # Snapshot the budget once for all slices; honor the opt-out and leave
    # nonlocal inputs and larger/unknown memory budgets unchanged.
    tune_budget = None
    local_source = await file_io(os.path.isfile, src_path)
    if getattr(_bot, "auto_cgroup_tune", getattr(conf, "AUTO_CGROUP_TUNE", True)):
        if local_source:
            try:
                memory = await file_io(read_container_memory)
                limit = int(memory.get("effective_limit_bytes") or memory.get("limit_bytes") or 0)
                if 0 < limit <= 4 * 1024**3:
                    vcpus = float(await file_io(read_container_vcpus) or 0)
                    if math.isfinite(vcpus) and vcpus > 0:
                        tune_budget = (limit, vcpus)
            except (OSError, TypeError, ValueError, AttributeError):
                pass
    nested = (rewrite_svt_nested_crf(enc_args, crf_val)
              if _extract_vcodec_token(enc_args) == "libsvtav1" else None)
    quality_args = nested if nested is not None else [*enc_args, rc_flag, str(int(round(crf_val)))]
    total_bytes = 0
    for idx, (st_s, dur_s) in enumerate(slices):
        memory = {}
        if local_source:
            # Re-read current usage for every sample, including when the user
            # opted out of automatic thread tuning.
            try:
                memory = await file_io(read_container_memory)
                require_encode_probe_headroom(
                    memory, getattr(_bot, "sampling_min_free_ram_mb", 128),
                )
            except RuntimeError as exc:
                LOGS.warning("[crf_probe] %s", exc)
                raise
        # Each measured sample is disposable; keep only one on disk at a time.
        async with temporary_directory(dir=work_dir, prefix=f"slice-{idx}-") as slice_dir:
            out_p = os.path.join(slice_dir, "sample.mkv")
            argv = [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-abort_on",
                "empty_output",
                "-threads",
                ht,
                "-ss",
                f"{st_s:.3f}",
                "-i",
                str(src_path),
                "-t",
                f"{dur_s:.3f}",
                "-map",
                "0:V:0",
                "-an",
                "-sn",
                "-dn",
                *quality_args,
                out_p,
            ]
            if tune_budget is not None:
                limit, vcpus = tune_budget
                argv, _ = apply_cgroup_tune(argv, cgroup_mem_bytes=limit, cgroup_vcpus=vcpus)
            av1_floor = None
            if "libsvtav1" in argv:
                from bot.utils.av1_probe_admission import (
                    prepare_av1_optional_probe, require_fresh_av1_probe_headroom,
                )

                argv, av1_floor = await prepare_av1_optional_probe(argv)
            argv = apply_ffmpeg_nice_args(argv)
            if av1_floor is not None:
                # The watcher needs the same explicit cgroup observation
                # that admitted this candidate, not the earlier general
                # sampling/tuning snapshot.
                memory = await require_fresh_av1_probe_headroom(av1_floor)
            async def operation():
                return await run_subprocess_exec(argv, timeout=timeout_per_slice)

            rc, _, err = await run_watched_probe(
                operation, memory=memory, read_memory=read_container_memory,
                stage="crf_probe", strict_av1_cgroup=av1_floor is not None,
            )
            if rc != 0 or not await file_io(os.path.isfile, out_p):
                raise RuntimeError(f"CRF probe slice {idx} failed ({tag}, rc={rc}): {err[-180:]}")
            if "libsvtav1" in argv:
                from bot.utils.av1_probe_admission import validate_av1_probe_output

                await validate_av1_probe_output(out_p, run_subprocess_exec, expected_duration=dur_s,
                                                require_video_duration=True)
            sample_bytes = await file_io(os.path.getsize, out_p)
            if sample_bytes <= 0:
                raise RuntimeError(f"CRF probe slice {idx} produced no sample bytes ({tag})")
        total_bytes += sample_bytes
    return total_bytes


def _video_probe_interval(profile: dict[str, Any], duration: float) -> tuple[float, float]:
    start = visual_track_start_offset(profile)
    available = max(0.0, duration - start)
    return start, min(available, visual_track_duration(profile) or available)


async def estimate_crf_for_target_size(
    src_path: str,
    ffmpeg_template: str,
    target_bytes: int,
    duration: float,
    work_dir: str,
    *,
    meta: dict[str, Any] | None = None,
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

    video_start, video_duration = _video_probe_interval(profile, duration)
    if video_duration <= 0:
        raise ValueError("Cannot sample video outside the requested media duration.")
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
    # The pinned SVT wrapper accepts integer CRFs; the nested dictionary
    # supports quarter steps. Project the rate actually used by the encode.
    crf_step = None
    if _extract_vcodec_token(enc_args) == "libsvtav1":
        crf_step = 0.25 if svt_nested_crf(enc_args) is not None else 1.0

    if video_duration <= 20.0:
        slice_dur = min(video_duration, max(1.0, min(6.0, video_duration * 0.5)))
        slices = [(max(0.0, (video_duration - slice_dur) * 0.5), slice_dur)]
    else:
        slice_dur = 4.0
        slices = [
            (video_duration * 0.18, slice_dur),
            (video_duration * 0.50, slice_dur),
            (video_duration * 0.80, slice_dur),
        ]
    slices = [(video_start + seek, length) for seek, length in slices]
    sampled_total_s = sum(d for _, d in slices)
    scale_factor = max(1.0, video_duration / max(0.5, sampled_total_s))

    await file_io(os.makedirs, work_dir or ".", exist_ok=True)
    async with temporary_directory(dir=work_dir or ".", prefix="tsize_", ignore_cleanup_errors=True) as probe_dir:
        async def _probe_pair():
            b1_slice = await _run_probe_slices(src_path, enc_args, rc_flag, slices, crf1, probe_dir, "c1")
            b2_slice = await _run_probe_slices(src_path, enc_args, rc_flag, slices, crf2, probe_dir, "c2")
            return b1_slice, b2_slice

        b1_s, b2_s = await asyncio.wait_for(_probe_pair(), timeout=timeout_s)
        full_v1 = int(round(b1_s * scale_factor))
        full_v2 = int(round(b2_s * scale_factor))
        chosen_crf, est_video = compute_secant_crf(
            crf1, full_v1, crf2, full_v2, video_budget,
            min_crf=min_crf, max_crf=max_crf, crf_step=crf_step,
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


# ======================================================================
# Pre-Encode Complexity Pre-Check & Adaptive CRF Nudge (`-acrf`)
# ======================================================================

VALID_ADAPTIVE_CRF_MODES = ("off", "nudge", "nudge_or_skip")
_ACRF_MIN_DURATION_S = 180.0
_ACRF_SKIP_RATIO_FLOOR = 1.12
_ACRF_RC_FLAGS = frozenset({"-crf", "-cq", "-qp", "-global_quality", "-crf:v", "-cq:v", "-qp:v", "-global_quality:v"})


def normalize_adaptive_crf_mode(value: Any) -> str:
    """Normalize `adaptive_crf_mode` setting into `off`, `nudge`, or `nudge_or_skip`."""
    if value is None or value is False:
        return "off"
    if value is True:
        return "nudge"
    low = str(value).strip().lower()
    if low in ("", "0", "false", "off", "no", "none"):
        return "off"
    if low in ("nudge", "on", "1", "true"):
        return "nudge"
    if low in ("nudge_or_skip", "skip", "auto", "both"):
        return "nudge_or_skip"
    return "off"


def parse_adaptive_crf_flag(value: Any) -> str | None:
    """Strictly parse per-job `-acrf` CLI flag (`on`, `nudge`, `skip`, `off`)."""
    if value is None:
        return None
    if isinstance(value, bool):
        return "nudge" if value else "off"
    low = str(value).strip().lower()
    if not low:
        return None
    if low in ("off", "0", "false", "no", "none"):
        return "off"
    if low in ("on", "1", "true", "nudge"):
        return "nudge"
    if low in ("skip", "nudge_or_skip", "auto", "both"):
        return "nudge_or_skip"
    raise ValueError(
        f"Invalid -acrf mode {value!r}. Use -acrf on, -acrf nudge, -acrf skip, or -acrf off."
    )


def _extract_numeric_crf(cmd: Any) -> tuple[str, float] | None:
    """Return `(rc_flag, float_value)` when command/template has an explicit numeric CRF-style value."""
    from bot.workers.encoders.encode import _cmd_tokens

    tokens = _cmd_tokens(cmd)
    output_start = max((i + 2 for i, tok in enumerate(tokens[:-1]) if tok == "-i"), default=0)
    if _extract_vcodec_token(tokens) == "libsvtav1":
        try:
            nested = svt_nested_crf(tokens[output_start:])
        except ValueError:
            # Do not nudge an ambiguous custom quality configuration.
            return None
        if nested is not None:
            return "-crf", nested
    for idx, tok in enumerate(tokens[output_start:], start=output_start):
        low = str(tok).strip().lower()
        if low in _ACRF_RC_FLAGS and idx + 1 < len(tokens):
            try:
                val = float(str(tokens[idx + 1]).strip())
                if math.isfinite(val) and 0.0 <= val <= 63.0:
                    return str(tok), val
            except ValueError:
                return None
    return None


def software_crf_upper_bound(vcodec: str) -> int:
    """Native software CRF range, not the narrower adaptive policy ceiling.

    SVT-AV1 and libaom both expose a 63 maximum. Keep the historical
    51 bound for other encoders rather than guessing hardware ranges.
    """
    return 63 if str(vcodec).lower() in {"libsvtav1", "libaom-av1"} else 51


def _max_crf_ceiling_for_codec(vcodec: str) -> float:
    low = str(vcodec or "").lower()
    if "svtav1" in low or "libaom" in low or "av1" in low:
        return 42.0
    if "264" in low or "avc" in low:
        return 36.0
    return 34.0


def replace_crf_in_command(cmd: Any, new_crf: float) -> Any:
    """Update numeric CRF/CQ/QP value in either a command string or argv token list."""
    if not cmd:
        return cmd
    if isinstance(cmd, (list, tuple)):
        tokens = [str(t) for t in cmd]
        vcodec = _extract_vcodec_token(tokens)
        output_start = max((i + 2 for i, tok in enumerate(tokens[:-1]) if tok == "-i"), default=0)
        if vcodec == "libsvtav1":
            nested = rewrite_svt_nested_crf(tokens[output_start:], new_crf)
            if nested is not None:
                return tokens[:output_start] + nested
        supports_fractional = ("libx264" in vcodec or "libx265" in vcodec) and not any(
            hw in vcodec for hw in ("_nvenc", "_qsv", "_vaapi", "_amf", "svtav1", "libaom")
        )
        crf_f = float(new_crf)
        if supports_fractional and abs(crf_f - round(crf_f)) > 1e-6:
            crf_str = f"{round(crf_f, 1):g}"
        else:
            crf_str = str(int(math.ceil(crf_f)))
        for idx, tok in enumerate(tokens[output_start:], start=output_start):
            if str(tok).strip().lower() in _ACRF_RC_FLAGS and idx + 1 < len(tokens):
                tokens[idx + 1] = crf_str
                return tokens
        return tokens
    return build_crf_updated_template(str(cmd), new_crf)


async def evaluate_adaptive_crf(
    src_path: str,
    ffmpeg_cmd: Any,
    input_bytes: int,
    duration: float,
    work_dir: str,
    *,
    mode: str = "off",
    max_output_ratio: float = 0.98,
    larger_output_policy: str = "warn",
    meta: dict[str, Any] | None = None,
    target_bytes: int | None = None,
    max_crf_delta: float = 2.5,
    timeout_s: float = 60.0,
) -> dict[str, Any]:
    """Run a low-RAM sequential 3x2s pre-check to nudge CRF up or skip predictable output bloat."""
    eff_mode = normalize_adaptive_crf_mode(mode)
    if eff_mode == "off":
        return {"action": "noop"}
    if target_bytes and int(target_bytes) > 0:
        return {"action": "noop"}
    if duration < _ACRF_MIN_DURATION_S or int(input_bytes or 0) <= 0:
        return {"action": "noop"}

    tmpl_str = (
        " ".join(shlex.quote(str(t)) for t in ffmpeg_cmd)
        if isinstance(ffmpeg_cmd, (list, tuple))
        else str(ffmpeg_cmd or "")
    )
    if not tmpl_str.strip():
        return {"action": "noop"}

    crf_info = _extract_numeric_crf(ffmpeg_cmd)
    if crf_info is None:
        return {"action": "noop"}
    _, cur_crf = crf_info

    settings = extract_base_encoder_settings(tmpl_str)
    vcodec = str(settings.get("vcodec") or "").lower()
    if not vcodec or vcodec == "copy":
        return {"action": "noop"}

    ceiling = _max_crf_ceiling_for_codec(vcodec)
    enc_args, rc_flag = _build_probe_video_args(settings)
    if "-threads" not in [str(x).lower() for x in enc_args]:
        enc_args.extend(["-threads", "2"])

    profile = meta or await probe_media_profile(src_path)
    video_start, video_duration = _video_probe_interval(profile, duration)
    if video_duration < _ACRF_MIN_DURATION_S:
        return {"action": "noop"}
    audio_bytes = _estimate_audio_bytes(tmpl_str, duration, profile)

    slices = [
        (video_duration * 0.20, 2.0),
        (video_duration * 0.50, 2.0),
        (video_duration * 0.80, 2.0),
    ]
    slices = [(video_start + seek, length) for seek, length in slices]
    sampled_s = sum(d for _, d in slices)
    scale_factor = max(1.0, video_duration / max(0.5, sampled_s))

    await file_io(os.makedirs, work_dir or ".", exist_ok=True)
    async with temporary_directory(dir=work_dir or ".", prefix="acrf_", ignore_cleanup_errors=True) as probe_dir:
        slice_video_bytes = await asyncio.wait_for(
            _run_probe_slices(src_path, enc_args, rc_flag, slices, cur_crf, probe_dir, "acrf"),
            timeout=timeout_s,
        )

    est_video_bytes = int(round(slice_video_bytes * scale_factor))
    container_overhead = int(round((est_video_bytes + audio_bytes) * 0.02))
    est_total_bytes = est_video_bytes + audio_bytes + container_overhead
    projected_ratio = est_total_bytes / float(input_bytes)

    eff_lop = str(larger_output_policy or "warn").strip().lower()
    if eff_mode == "nudge_or_skip" and projected_ratio >= _ACRF_SKIP_RATIO_FLOOR and eff_lop == "upload_original":
        pct_over = int(round((projected_ratio - 1.0) * 100))
        note = f"⚡ Pre-check skipped encode (projected +{pct_over}% larger); kept original"
        LOGS.info(
            f"[acrf] Projected ratio={projected_ratio:.2f}x >= {_ACRF_SKIP_RATIO_FLOOR:.2f}x "
            "(policy=upload_original); proposing original pending final media policy"
        )
        return {
            "action": "skip_original",
            "old_crf": cur_crf,
            "new_crf": None,
            "projected_ratio": round(projected_ratio, 3),
            "est_total_bytes": est_total_bytes,
            "note": note,
        }

    eff_max_ratio = max(0.5, min(2.0, float(max_output_ratio or 0.98)))
    if projected_ratio > eff_max_ratio and cur_crf < ceiling:
        raw_delta = 6.0 * math.log2(projected_ratio / eff_max_ratio)
        capped_delta = min(float(max_crf_delta), max(0.5, round(raw_delta * 2.0) / 2.0))
        new_crf = min(ceiling, round(cur_crf + capped_delta, 1))
        if abs(new_crf - round(new_crf)) < 1e-6:
            new_crf = float(int(round(new_crf)))
        supports_fractional = ("libx264" in vcodec or "libx265" in vcodec) and not any(
            hw in vcodec for hw in ("_nvenc", "_qsv", "_vaapi", "_amf", "svtav1", "libaom")
        )
        if vcodec == "libsvtav1" and svt_nested_crf(enc_args) is not None:
            # Keep the existing maximum nudge policy on the native
            # quarter grid rather than overshooting to an integer.
            new_crf = math.floor(min(ceiling, cur_crf + capped_delta) * 4) / 4
        elif not supports_fractional:
            new_crf = float(int(min(ceiling, math.ceil(cur_crf + capped_delta))))
        if new_crf > cur_crf:
            LOGS.info(
                f"[acrf] Projected ratio={projected_ratio:.2f}x > {eff_max_ratio:.2f}x; "
                f"nudged CRF {cur_crf:g} -> {new_crf:g}"
            )
            return {
                "action": "nudge",
                "old_crf": cur_crf,
                "new_crf": new_crf,
                "projected_ratio": round(projected_ratio, 3),
                "est_total_bytes": est_total_bytes,
                "note": f"Adaptive CRF {cur_crf:g}→{new_crf:g} (est {projected_ratio:.2f}x)",
            }

    return {
        "action": "noop",
        "old_crf": cur_crf,
        "new_crf": cur_crf,
        "projected_ratio": round(projected_ratio, 3),
        "est_total_bytes": est_total_bytes,
        "note": None,
    }


