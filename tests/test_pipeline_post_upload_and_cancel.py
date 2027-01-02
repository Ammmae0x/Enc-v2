"""Regression tests for post-upload pipeline errors and double-cancel coordinator cleanup."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from bot.config import _bot
from bot.workers.auto import pipeline, transcode as tc
from bot.workers.auto.pipeline_context import UploadJobContext
from bot.workers.uploaders import coordinator
from bot.workers.uploaders.coordinator import UploadResult, UploadStageResult


def _make_ctx(qid, out_path):
    return UploadJobContext(
        queue_id=qid,
        name="v.mkv",
        fname="v.mkv",
        out=str(out_path),
        dl_to_clean=None,
        dl_client=None,
        enc_id="enc_post",
        cancel_token="enc_post",
        log_enc_id=None,
        chat_id=qid[0],
        target_chat_id=qid[0],
        target_c_id=qid[0],
        delivery_chat_override=False,
        sender_id=1,
        sender_id_num=1,
        message=None,
        msg_p=None,
        op=None,
        log_channel=None,
        thumb_path=None,
        video_cover_override=None,
        caption="cap",
        caption_template="",
        caption_context={},
        caption_parse_mode=None,
        upload_targets=("telegram",),
        ckpt_uploaded_targets=(),
        checkpoint_stage="ENCODED",
        pass_idx=0,
        select=None,
        template_hash="hash_post",
        variant_fp=None,
        content_category=None,
        spoiler=False,
        video_settings={},
        quiet_mode=False,
        org_size=100,
        out_size=50,
        dtime="1s",
        etime="1s",
        dl_s=1.0,
        encode_s=1.0,
        input_duration=10.0,
        mux_msg="",
        rec_height=720,
        rec_uid="uid_post",
        avg_fps=30.0,
        job_preset_name="",
        smart_remuxed=False,
        smart_remux_note="",
        hw_fallback_used=False,
        oom_fallback_used=False,
        target_size_note="",
        watermark_note="",
        hdr_note="",
        vfr_guard_note="",
        container_guard_note="",
        size_guard_note="",
        autocrop_note="",
        hardsub_note="",
        loudnorm_note="",
        smart_audio_note="",
        acrf_note="",
        track_policy_note="",
        autorule_note="",
        dup_info=None,
        lineage={},
        resumed_stage=None,
        cached_dl=False,
        used_prefetch=False,
        src_uri=None,
        rlsgrp="",
        sminfo="",
        f=None,
        ani=None,
        n=None,
        param_file="",
        fchannel=None,
        fbanner=None,
        fsticker=None,
        fcodec=None,
        remaining_jobs=0,
        pending_files=(),
        job_val=["v.mkv", (1, None), ("v", "f", ("tg", ""), None, (None, None))],
        meta={},
        out_profile=None,
        src_meta=None,
    )


@pytest.mark.asyncio
async def test_post_upload_exception_retires_without_recording_failure(tmp_path):
    out_f = tmp_path / "delivered.mkv"
    out_f.write_bytes(b"encoded-data")
    qid = (901, 1001)
    orig_q, orig_m, orig_b = dict(_bot.queue), dict(_bot.queue_meta), dict(_bot.batch_queue)
    orig_f, orig_a = list(getattr(_bot, "failed_jobs", []) or []), dict(tc._job_attempts)
    try:
        _bot.queue.clear()
        _bot.queue[qid] = ["v.mkv", (1, None), ("v", "f", ("tg", ""), None, (None, None))]
        _bot.queue_meta.clear()
        _bot.queue_meta[qid] = {}
        _bot.batch_queue.clear()
        _bot.failed_jobs = []
        tc._job_attempts.clear()

        ctx = _make_ctx(qid, out_f)
        msg_obj = SimpleNamespace(id=555, video=SimpleNamespace(file_unique_id="out_uid_1"))
        ok_stage = UploadStageResult(
            telegram=UploadResult(
                destination="telegram",
                success=True,
                state="SUCCESS",
                message=msg_obj,
                messages=[msg_obj],
                part_count=1,
            )
        )
        schedule_retry = AsyncMock(return_value=False)
        record_failure = AsyncMock()
        mgr = pipeline.UploadPipelineManager()

        with (
            patch.object(tc, "upload_to_all", AsyncMock(return_value=ok_stage)),
            patch("bot.workers.auto.stage3_previews.run_stage3_post_previews", AsyncMock(side_effect=RuntimeError("preview exploded"))),
            patch.object(tc, "record_encode_history", AsyncMock()),
            patch("bot.utils.quarantine_utils.record_success", AsyncMock()),
            patch.object(tc, "schedule_retry", schedule_retry),
            patch.object(tc, "record_failure", record_failure),
            patch.object(tc, "save2db_queue_and_batches", AsyncMock(return_value=True)),
            patch.object(tc, "logger", AsyncMock()),
            patch("bot.utils.journal_utils.clear_checkpoint"),
        ):
            await mgr._process_job(ctx)

        schedule_retry.assert_not_awaited()
        record_failure.assert_not_awaited()
        assert qid not in _bot.queue
        assert _bot.failed_jobs == []
        assert not out_f.exists()
    finally:
        _bot.queue.clear(); _bot.queue.update(orig_q)
        _bot.queue_meta.clear(); _bot.queue_meta.update(orig_m)
        _bot.batch_queue.clear(); _bot.batch_queue.update(orig_b)
        _bot.failed_jobs = orig_f
        tc._job_attempts.clear(); tc._job_attempts.update(orig_a)


@pytest.mark.asyncio
async def test_post_upload_exception_with_failed_retirement_preserves_output(tmp_path):
    """Negative control: if retiring the delivered job fails, retain queue row, output, and checkpoint."""
    out_f = tmp_path / "keep.mkv"
    out_f.write_bytes(b"encoded-data")
    qid = (901, 1002)
    orig_q, orig_m, orig_b = dict(_bot.queue), dict(_bot.queue_meta), dict(_bot.batch_queue)
    orig_f, orig_a = list(getattr(_bot, "failed_jobs", []) or []), dict(tc._job_attempts)
    try:
        _bot.queue.clear()
        _bot.queue[qid] = ["v.mkv", (1, None), ("v", "f", ("tg", ""), None, (None, None))]
        _bot.queue_meta.clear()
        _bot.queue_meta[qid] = {}
        _bot.batch_queue.clear()
        _bot.failed_jobs = []
        tc._job_attempts.clear()

        ctx = _make_ctx(qid, out_f)
        msg_obj = SimpleNamespace(id=556, video=SimpleNamespace(file_unique_id="out_uid_2"))
        ok_stage = UploadStageResult(
            telegram=UploadResult(
                destination="telegram",
                success=True,
                state="SUCCESS",
                message=msg_obj,
                messages=[msg_obj],
                part_count=1,
            )
        )
        preserved = []
        record_failure = AsyncMock()
        mgr = pipeline.UploadPipelineManager()

        with (
            patch.object(tc, "upload_to_all", AsyncMock(return_value=ok_stage)),
            patch("bot.workers.auto.stage3_previews.run_stage3_post_previews", AsyncMock(side_effect=RuntimeError("preview exploded"))),
            patch.object(tc, "record_encode_history", AsyncMock()),
            patch("bot.utils.quarantine_utils.record_success", AsyncMock()),
            patch.object(tc, "schedule_retry", AsyncMock(return_value=False)),
            patch.object(tc, "record_failure", record_failure),
            patch.object(tc, "save2db_queue_and_batches", AsyncMock(return_value=False)),
            patch.object(tc, "logger", AsyncMock()),
            patch.object(mgr, "_ensure_checkpoint_preserved", side_effect=preserved.append),
        ):
            await mgr._process_job(ctx)

        record_failure.assert_not_awaited()
        assert qid in _bot.queue
        assert out_f.exists()
        assert len(preserved) == 1
    finally:
        _bot.queue.clear(); _bot.queue.update(orig_q)
        _bot.queue_meta.clear(); _bot.queue_meta.update(orig_m)
        _bot.batch_queue.clear(); _bot.batch_queue.update(orig_b)
        _bot.failed_jobs = orig_f
        tc._job_attempts.clear(); tc._job_attempts.update(orig_a)


@pytest.mark.asyncio
async def test_coordinator_double_cancel_waits_for_peer_settlement():
    tg_started = asyncio.Event()
    tg_cleanup_done = asyncio.Event()
    turbo_cleanup_done = asyncio.Event()

    async def fake_tg(*_a, **_kw):
        tg_started.set()
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            await asyncio.sleep(0.12)
            tg_cleanup_done.set()
            raise

    async def fake_turbo(*_a, **_kw):
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            await asyncio.sleep(0.08)
            turbo_cleanup_done.set()
            raise

    with (
        patch.object(coordinator, "_upload_telegram", side_effect=fake_tg),
        patch.object(coordinator, "_upload_turbo", side_effect=fake_turbo),
        patch("bot.utils.transfer_watchdog.transfer_limit", return_value=2),
    ):
        task = asyncio.create_task(
            coordinator.upload_to_all(
                "x.mp4", 1, None, "", "", None, 1, "id1",
                targets=["telegram", "turbo"],
            )
        )
        await tg_started.wait()
        task.cancel()
        await asyncio.sleep(0.02)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert tg_cleanup_done.is_set()
    assert turbo_cleanup_done.is_set()
