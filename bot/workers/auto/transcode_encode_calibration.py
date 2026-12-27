"""Prepare, encode and verify a local delivery artifact."""
from __future__ import annotations

import math

from . import transcode as tc


def _adaptive_calibration_decision(ctx):
    """Only calibrate against an encode that actually used the recommendation."""
    decisions = ctx.decisions
    decision = decisions.get("adaptive_decision")
    if not isinstance(decision, dict) or decision.get("mode") != "auto" or not decisions.get("adaptive_applied"):
        return None
    if any(getattr(ctx, key, None) for key in ("_ckpt", "kept_original_path", "smart_remuxed", "hw_fallback_used")):
        return None
    if decisions.get("quality_retry") or getattr(getattr(ctx, "encode", None), "_oom_fallback_used", False):
        return None
    if (getattr(ctx, "_qmeta_job", None) or {}).get("retry_crf") is not None:
        return None
    return decision


def _encode_duration_ms(ctx) -> float | None:
    """Do not invent an elapsed duration when either timestamp is unknown."""
    try:
        start, end = float(ctx._set), float(ctx.eet)
    except (AttributeError, TypeError, ValueError, OverflowError):
        return None
    if not (math.isfinite(start) and math.isfinite(end) and 0 < start <= end):
        return None
    return (end - start) * 1000.0


async def record_calibration(ctx, _sg_in_b, _sg_out_b):
    try:
        from bot.utils import adaptive_brain, job_timeline

        calibration_decision = _adaptive_calibration_decision(ctx)
        if adaptive_brain.is_enabled() and calibration_decision is not None and _sg_out_b > 0:
            await tc.asyncio.to_thread(
                adaptive_brain.record_actual_outcome,
                calibration_decision,
                _sg_out_b,
                input_bytes=_sg_in_b,
                persist=True,
            )
        jid = str(getattr(ctx, "_id", None) or getattr(ctx, "queue_id", "") or "")
        if job_timeline.is_enabled() and jid:
            enc_ms = _encode_duration_ms(ctx)
            saved_pct = round(((_sg_in_b - _sg_out_b) / _sg_in_b) * 100.0, 1) if _sg_in_b > 0 and _sg_out_b > 0 else None
            dec = ctx.decisions if isinstance(ctx.decisions, dict) else {}
            tl_meta = {
                "name": str(ctx.name or ""),
                "preset": ctx._job_preset_name,
                "input_bytes": _sg_in_b or None,
                "output_bytes": _sg_out_b or None,
                "saved_pct": saved_pct,
            }
            for _rk in ("peak_cgroup_mb", "peak_anon_mb", "peak_ffmpeg_rss_mb", "oom_events_delta",
                        "ram_launch_tier", "ram_launch_reason", "ram_governor_state", "ram_effective_threads",
                        "ram_available_mb", "ram_filter_threads", "ram_lookahead", "ram_pressure_events",
                        "ram_oom_cooldown_s", "ram_shm_staged", "ram_initial_tier"):
                if _rk in dec:
                    tl_meta[_rk] = dec[_rk]
            await tc.asyncio.to_thread(
                job_timeline.record_event,
                jid,
                "encoded",
                duration_ms=enc_ms,
                peak_ram_mb=dec.get("peak_cgroup_mb") or None,
                ffmpeg_args=ctx.nani,
                meta=tl_meta,
                persist=True,
            )
    except Exception as _mos_enc_exc:  # noqa: BLE001
        tc.LOGS.debug(f"[media_os] Post-encode hooks skipped: {_mos_enc_exc}")
