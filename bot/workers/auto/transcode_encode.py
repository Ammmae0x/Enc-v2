"""Prepare, encode and verify a local delivery artifact."""
from __future__ import annotations

from . import transcode as tc
from .transcode_encode_calibration import (
    _adaptive_calibration_decision,
    _encode_duration_ms,
    record_calibration,
)
from .transcode_encode_exec import (
    execute_attempts,
    run_encode,
)
from .transcode_encode_policy import (
    _apply_media_os_encode_hooks,
    _apply_studio_plan_to_command,
    _early_autosub_profile,
    _finalize_media_policy,
    _merge_ffmpeg_filter_arg,
    _picture_validation,
    _prepare_low_ram_autosub,
    _read_mux_args,
    _studio_output_index,
    _studio_output_start,
    _studio_selected_track_metadata,
)

__all__ = (
    "_adaptive_calibration_decision",
    "_apply_media_os_encode_hooks",
    "_apply_studio_plan_to_command",
    "_early_autosub_profile",
    "_encode_duration_ms",
    "_finalize_media_policy",
    "_merge_ffmpeg_filter_arg",
    "_picture_validation",
    "_prepare_low_ram_autosub",
    "_read_mux_args",
    "_studio_output_index",
    "_studio_output_start",
    "_studio_selected_track_metadata",
    "encode_media",
    "execute_attempts",
    "record_calibration",
)


async def encode_media(ctx: tc.TranscodeJob):
    """Prepare, encode and verify a local delivery artifact."""
    from bot.utils.disk_governor import minimum_free_gib, reclaim_if_low

    floor = minimum_free_gib()
    if floor > 0 and ctx.resume.stage not in ctx.post_encode_stages:
        status = await reclaim_if_low("encode", floor, active_qid=ctx.queue_id)
        if not status["ok"]:
            if await tc.schedule_retry(ctx.queue_id, "Insufficient disk space before encoding"):
                ctx.keep_job_map = True
                ctx.keep_journal_ckpt = True
                return
            await tc.record_failure(
                ctx.queue_id, ctx.name, "Insufficient disk space before encoding",
                job_val=ctx.job_val, err_type="DISK_PRESSURE",
            )
            await tc.retire_job(ctx)
            return
    return await run_encode(ctx, _invalid_output, _invalid_final)


async def _invalid_output(ctx, out_err):
    tc.LOGS.error(f"[thing] Output validation failed: {out_err}")
    stderr_summary = ctx.encode.get_stderr_text()[-500:] if hasattr(ctx.encode, 'get_stderr_text') else ''
    if stderr_summary:
        tc.LOGS.error(f"[thing] FFmpeg stderr tail: {stderr_summary}")
    try:
        if ctx.op:
            await tc.edit_message(
                ctx.op,
                f"`Output validation failed: {out_err}`",
                buttons=[],
                force=True,
                min_interval=0.0,
                priority=tc.tg_gate.PRIORITY_P1_IMPORTANT,
            )
        if ctx.msg_p:
            await tc.edit_message(
                ctx.msg_p,
                f"`Output validation failed: {out_err}`",
                buttons=[],
                force=True,
                min_interval=0.0,
                priority=tc.tg_gate.PRIORITY_P1_IMPORTANT,
            )
    except Exception:
        pass
    await tc.record_failure(
        ctx.queue_id,
        ctx.name,
        out_err or "Output validation failed",
        job_val=ctx.job_val,
        timeline_job_id=ctx._id,
        err_type="OUTPUT_INVALID",
    )
    tc._record_quiet_job_outcome(ok=False, queue_id=ctx.queue_id, batch=ctx.is_batch, name=ctx.name)
    await tc.retire_job(ctx)
    if (
        ctx.out
        and not ctx.kept_original_path
        and (not ctx.dl or tc.os.path.abspath(ctx.out) != tc.os.path.abspath(ctx.dl))
    ):
        await tc.asyncio.to_thread(tc.s_remove, ctx.out)


async def _invalid_final(ctx, final_err):
    tc.LOGS.error(f"[thing] FINAL OUTPUT VALIDATION FAILED: {final_err}")
    try:
        if ctx.op:
            await tc.edit_message(
                ctx.op,
                f"`Final output validation failed: {final_err}`",
                buttons=[],
                force=True,
                min_interval=0.0,
                priority=tc.tg_gate.PRIORITY_P1_IMPORTANT,
            )
        if ctx.msg_p:
            await tc.edit_message(
                ctx.msg_p,
                f"`Final output validation failed: {final_err}`",
                buttons=[],
                force=True,
                min_interval=0.0,
                priority=tc.tg_gate.PRIORITY_P1_IMPORTANT,
            )
    except Exception:
        pass
    await tc.record_failure(
        ctx.queue_id,
        ctx.name,
        final_err or "Output validation failed",
        job_val=ctx.job_val,
        timeline_job_id=ctx._id,
        err_type="OUTPUT_INVALID",
    )
    tc._record_quiet_job_outcome(ok=False, queue_id=ctx.queue_id, batch=ctx.is_batch, name=ctx.name)
    await tc.retire_job(ctx)
    if (
        ctx.out
        and not ctx.kept_original_path
        and (not ctx.dl or tc.os.path.abspath(ctx.out) != tc.os.path.abspath(ctx.dl))
    ):
        await tc.asyncio.to_thread(tc.s_remove, ctx.out)
