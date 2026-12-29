"""Bounded preflight for local files. Never run a trial encode to predict savings."""

from __future__ import annotations

import asyncio
import math
import re
from dataclasses import dataclass
from pathlib import Path
from statistics import median

CEILINGS = {"h264": 0.060, "hevc": 0.040, "av1": 0.030}


@dataclass(frozen=True, slots=True)
class ContentProfile:
    classification: str
    codec: str
    bppf: float | None
    motion: float | None = None


def positive(value):
    try:
        n = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return n if math.isfinite(n) and n > 0 and not isinstance(value, bool) else 0.0


def profile_source(meta, settings=None, motion=None):
    settings = settings or {}
    codec = str(meta.get("vcodec") or "").lower()
    pixels = math.prod(positive(meta.get(k)) for k in ("width", "height", "fps"))
    # Mux bitrate includes other tracks and is insufficient proof of video efficiency.
    rate = positive(meta.get("vbitrate_bps"))
    bppf = positive(rate / pixels) if pixels else 0
    ceiling = positive(settings.get(f"smart_skip_{codec}_bppf", CEILINGS.get(codec)))
    if not bppf:
        kind = "STANDARD"
    elif ceiling and bppf <= ceiling and positive(meta.get("duration")):
        kind = "ALREADY_EFFICIENT"
    elif motion is not None:
        kind = (
            "LOW_COMPLEXITY"
            if motion < 3
            else "HIGH_COMPLEXITY"
            if motion > 18
            else "STANDARD"
        )
    elif bppf >= 0.18 or (positive(meta.get("fps")) >= 50 and bppf > 0.09):
        kind = "HIGH_COMPLEXITY"
    elif 0.04 <= bppf <= 0.075:
        kind = "LOW_COMPLEXITY"
    else:
        kind = "STANDARD"
    return ContentProfile(kind, codec, bppf or None, motion)


async def sample_motion(path, meta):
    from bot.utils import encode_ram_state, media_sampling

    if (
        encode_ram_state.overlap_state() == "PRESSURE"
        or encode_ram_state.cooldown()
        or positive(meta.get("duration")) < 2
        or not path
        or "://" in str(path)
    ):
        return None
    try:
        # One seek, eight tiny frames, one decoder thread and bounded diagnostic output.
        log = await media_sampling.run(
            "-ss",
            positive(meta["duration"]) * 0.35,
            "-i",
            path,
            "-map",
            "0:V:0",
            "-an",
            "-sn",
            "-frames:v",
            8,
            "-vf",
            "scale=128:72,signalstats,metadata=print:key=lavfi.signalstats.YDIF",
            "-f",
            "null",
            "-",
            timeout=1.4,
            encode_sample=True,
        )
        changes = re.findall(r"lavfi\.signalstats\.YDIF=([0-9.]+)", log)
        return median(float(v) for v in changes[1:]) if len(changes) >= 4 else None
    except (TimeoutError, RuntimeError, OSError, ValueError):
        return None


def estimate_savings(records, codec, preset, meta):
    from bot.utils.history_utils import (
        is_completed_history_record,
        res_bucket_for_height,
    )
    from bot.workers.encoders.encode_fallback import _codec_family

    size, duration = positive(meta.get("size_bytes")), positive(meta.get("duration"))
    if not size or not duration or not codec:
        return None
    rates = []
    for row in records[-128:]:
        if (
            not isinstance(row, dict)
            or not is_completed_history_record(row)
            or row.get("remuxed")
            or _codec_family(str(row.get("codec"))) != codec
            or (row.get("preset") or "") != (preset or "")
            or res_bucket_for_height(row.get("height"))
            != res_bucket_for_height(meta.get("height"))
        ):
            continue
        seconds, output = (
            positive(row.get("media_seconds")),
            positive(row.get("output_bytes")),
        )
        if seconds and output:
            rates.append(output / seconds)
    if len(rates) < 3:
        return None
    return round(max(-999, 100 * (1 - median(rates) * duration / size)), 1)


def decide(
    cmd,
    meta,
    profile,
    settings,
    *,
    blocked=False,
    locked=False,
    savings=None,
    tuned=False,
):
    """Return a new command, whether video was copied, and a safe fixed-format reason."""
    from bot.utils.target_size import _extract_numeric_crf, replace_crf_in_command, software_crf_upper_bound
    from bot.workers.encoders.encode_fallback import (
        _codec_family,
        maybe_prepare_smart_remux,
    )

    if blocked or locked or not isinstance(cmd, list) or not profile.bppf:
        return cmd, False, "required output or insufficient metadata"
    from bot.workers.encoders.encode_cmd import _find_ffmpeg_output_pos

    out = _find_ffmpeg_output_pos(cmd)
    if out >= len(cmd) or any(x not in ("-y", "-n") for x in cmd[out + 1 :]):
        return cmd, False, "ambiguous output"
    flags = [str(x).lower() for x in cmd]
    targets = [
        flags[i + 1]
        for i, x in enumerate(flags[:-1])
        if x in ("-c:v", "-codec:v", "-vcodec", "-c:v:0")
    ]
    if (
        len(targets) != 1
        or flags.count("-i") != 1
        or any(
            x in flags
            for x in (
                "-pass",
                "-fs",
                "-ss",
                "-to",
                "-t",
                "-b:v",
                "-filter_complex",
                "-lavfi",
                "-c",
                "-codec",
            )
        )
    ):
        return cmd, False, "complex or constrained command"
    target = _codec_family(targets[0])
    if target is None:
        return cmd, False, "unsupported encoder"
    reason = "standard encode"
    if (
        settings.get("smart_skip_efficient")
        and profile.classification == "ALREADY_EFFICIENT"
    ):
        reason = "output requires encode"
        compatible = {
            ".mkv": set(CEILINGS),
            ".mp4": set(CEILINGS),
            ".mov": {"h264", "hevc"},
            ".m4v": {"h264"},
        }
        if savings is not None and savings >= settings.get(
            "smart_skip_min_savings_pct", 5
        ):
            reason = "projected savings exceed threshold"
        elif (
            profile.codec in compatible.get(Path(cmd[out]).suffix.lower(), set())
            and meta.get("pix_fmt") in ("yuv420p", "yuv420p10le", "yuvj420p")
            and len(meta.get("video_streams") or []) <= 1
            and not any(
                f.startswith(
                    ("-profile:v", "-level", "-tag:v", "-vtag", "-disposition:v")
                )
                for f in flags
            )
            and not any(
                f == "-map"
                and not re.fullmatch(r"0(?::[vasdt](?::\d+)?)?\??", flags[i + 1])
                for i, f in enumerate(flags[:-1])
            )
        ):
            rewritten, copied, _ = maybe_prepare_smart_remux(
                cmd,
                meta,
                max_kbps=0,
                max_height=0,
                allow_more_efficient=bool(settings.get("smart_skip_cross_codec")),
            )
            if copied:
                return (
                    rewritten,
                    True,
                    f"copy {profile.codec} at {profile.bppf:.4f} bppf",
                )
    if settings.get("auto_content_tune") and not tuned and flags.count("-crf") == 1:
        crf = _extract_numeric_crf(cmd)
        delta = (
            -1
            if profile.classification == "HIGH_COMPLEXITY" or profile.bppf < 0.025
            else int(profile.classification == "LOW_COMPLEXITY")
        )
        ceiling = software_crf_upper_bound(targets[0])
        if delta and crf and crf[0] == "-crf" and 1 <= crf[1] + delta <= ceiling:
            return (
                replace_crf_in_command(cmd, crf[1] + delta),
                False,
                f"{reason}, CRF {delta:+d}",
            )
    return cmd, False, reason


async def apply(ctx, cmd, *, constrained):
    from bot.config import _bot
    from bot.utils import job_timeline
    from bot.utils.media_profile import probe_media_profile
    from bot.workers.encoders.encode_fallback import _codec_family

    settings, job = ctx.policies, ctx._qmeta_job or {}
    meta = ctx._src_meta or await probe_media_profile(ctx.dl) or {}
    motion = (
        await sample_motion(ctx.dl, meta)
        if settings.get("content_complexity_sample") and not constrained
        else None
    )
    profile = profile_source(meta, settings, motion)
    codec = (
        next(
            (
                _codec_family(cmd[i + 1])
                for i, x in enumerate(cmd[:-1])
                if x in ("-c:v", "-codec:v", "-vcodec", "-c:v:0")
            ),
            None,
        )
        if isinstance(cmd, list)
        else None
    )
    savings = estimate_savings(
        _bot.encode_history.get("records", []), codec, ctx._job_preset_name, meta
    )
    locks = set(job.get("explicit_fields") or ())
    if ctx.smart_remuxed:
        copied, reason = True, "existing copy policy"
    else:
        cmd, copied, reason = decide(
            cmd,
            meta,
            profile,
            settings,
            savings=savings,
            blocked=constrained
            or bool(ctx.decisions.get("trim") or job.get("target_size_bytes")),
            locked=bool(
                locks.intersection(
                    {"codec", "vcodec", "crf", "preset", "quality", "target"}
                )
                or job.get("retry_crf") is not None
                or job.get("crf") is not None
            ),
            tuned=bool(
                ctx.acrf_note
                or ctx.decisions.get("adaptive_applied")
                or settings.get("sample_crf_tuner")
                or settings.get("content_classifier_mode") == "auto_tune"
            ),
        )
    label = "unknown" if savings is None else f"{savings:g}%"
    note = f"{profile.classification} · {reason} · estimated savings {label}"
    ctx.decisions.update(
        smart_skip_reason=reason,
        estimated_savings_pct=savings,
        content_complexity=profile.classification,
        content_note=note,
    )
    if copied:
        ctx.smart_remuxed, ctx.smart_remux_note = True, note
    if job_timeline.is_enabled():
        await asyncio.to_thread(
            job_timeline.record_event,
            ctx._id,
            "adaptive_decision",
            detail=note,
            meta={
                k: ctx.decisions[k]
                for k in (
                    "content_complexity",
                    "smart_skip_reason",
                    "estimated_savings_pct",
                )
            },
        )
    return cmd
