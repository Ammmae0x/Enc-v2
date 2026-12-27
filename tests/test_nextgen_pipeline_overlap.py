"""Stage 1 (P1) tests for 3-stage overlapped UploadPipelineManager, backpressure, disk guard,
context isolation, /cancel isolation, SIGTERM checkpoint preservation, /settings toggle, and /health."""

from __future__ import annotations

import asyncio
import contextlib
import os
import time
from dataclasses import FrozenInstanceError
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from bot.config import _bot, conf
from bot.startup import after as after_mod
from bot.utils import journal_utils, telemetry
from bot.utils.bot_utils import code, decode, enc_canceller, u_cancelled
from bot.utils.bot_utils import encode_info as einfo
from bot.utils.bot_utils import encode_job as ejob
from bot.utils.ui_utils import get_button_data_str, get_button_text
from bot.workers.auto import pipeline as pipeline_mod
from bot.workers.auto import transcode
from bot.workers.auto.pipeline import (
    UploadJobContext,
    UploadPipelineManager,
    is_pipeline_overlap_enabled,
    upload_pipeline,
)
from bot.workers.handlers import e_callbacks
from bot.workers.handlers import queue as queue_mod
from bot.workers.handlers import settings as settings_mod
from bot.workers.uploaders.coordinator import UploadResult, UploadStageResult


def _btn_data(btn) -> str:
    return get_button_data_str(btn)


def _btn_text(btn) -> str:
    return get_button_text(btn)


def _make_queue_entry(name: str, sender_id: int = 123456789):
    media_msg = MagicMock(empty=False, media="video", id=500)
    return [name, (sender_id, media_msg), (None, None, ("tg", "None"), None, (False, None))]


def _make_owner_event(sender_id: int = 123456789, chat_id: int = -1001):
    ev = MagicMock()
    ev.sender_id = sender_id
    ev.chat_id = chat_id
    ev.id = 999
    ev.is_reply = False
    ev.reply = AsyncMock()
    ev.delete = AsyncMock()
    return ev


@pytest.mark.asyncio
@pytest.mark.parametrize("gallery_recovers", [False, True])
@pytest.mark.parametrize("want_sheet", [False, True])
async def test_overlapped_job_n_upload_runs_concurrently_with_job_n1_encode(tmp_path, monkeypatch, gallery_recovers, want_sheet):
    """Job N uploads in Stage 3 concurrently while Stage 2 encodes Job N+1 (strictly 1 FFmpeg at a time)."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "downloads").mkdir()
    (tmp_path / "encode").mkdir()
    (tmp_path / "temp").mkdir()
    (tmp_path / "ffmpeg.txt").write_text("ffmpeg -i {} -c:v libx265 {} -y\n", encoding="utf-8")

    settings_mod.update_runtime_setting("pipeline_overlap", True, persist=False)
    monkeypatch.setattr(_bot, "screenshot_source", "original")
    monkeypatch.setattr(_bot, "contact_sheet_source", "encoded")
    monkeypatch.setattr(_bot, "auto_sheet", want_sheet)
    monkeypatch.setattr(_bot, "auto_sample", True)
    monkeypatch.setattr(_bot, "auto_sample_min_duration", 90)
    mock_screens = AsyncMock(return_value=[])
    mock_sheet = AsyncMock(return_value=(str(tmp_path / "sheet.jpg"), {}))
    async def gate(label, **kwargs):
        return not (label == "gallery" and gallery_recovers)
    gate_mock = AsyncMock(side_effect=gate)
    monkeypatch.setattr(telemetry, "wait_for_stage3_ram_gate", gate_mock)
    monkeypatch.setattr(telemetry, "should_serialize_stage3", lambda: True)

    q1 = (-1001, 101)
    q2 = (-1001, 102)
    _bot.queue[q1] = _make_queue_entry("ep1.mkv")
    _bot.queue[q2] = _make_queue_entry("ep2.mkv")

    job1_upload_started = asyncio.Event()
    allow_job1_upload_finish = asyncio.Event()
    job2_encode_while_job1_uploading = False
    active_encodes = 0
    max_concurrent_encodes = 0
    uploaded_order: list[str] = []
    status_id_counter = [1000]

    def _dl_factory(*_args, **_kwargs):
        dl_obj = MagicMock(is_cancelled=False, download_error=None, path=None)
        dl_obj.un_register = MagicMock()

        async def _start(name, *_a, **_kw):
            p = str(tmp_path / "downloads" / name)
            with open(p, "wb") as fh:
                fh.write(b"input-video-bytes-0123456789")
            dl_obj.path = p
            return p

        async def _clean():
            if dl_obj.path and os.path.exists(dl_obj.path):
                os.remove(dl_obj.path)

        dl_obj.start = _start
        dl_obj.clean_download = _clean
        return dl_obj

    def _enc_factory(*_args, **_kwargs):
        enc_obj = MagicMock()
        enc_obj.process = SimpleNamespace(returncode=0)
        enc_obj.is_cancelled = False
        enc_obj._oom_fallback_used = False

        async def _start(cmd):
            nonlocal active_encodes, max_concurrent_encodes, job2_encode_while_job1_uploading
            active_encodes += 1
            max_concurrent_encodes = max(max_concurrent_encodes, active_encodes)
            out_path = cmd[-2] if cmd[-1] == "-y" else cmd[-1]
            with open(out_path, "wb") as fh:
                fh.write(b"encoded-output-bytes")
            if "ep2" in str(out_path) and job1_upload_started.is_set() and not allow_job1_upload_finish.is_set():
                job2_encode_while_job1_uploading = True

        async def _await_comp():
            nonlocal active_encodes
            await asyncio.sleep(0.01)
            active_encodes -= 1
            return b"", b""

        enc_obj.start = _start
        enc_obj.callback = AsyncMock()
        enc_obj.await_completion = _await_comp
        return enc_obj

    async def _fake_upload_to_all(*, filepath, title=None, **_kwargs):
        uploaded_order.append(str(title))
        if title == "ep1.mkv":
            job1_upload_started.set()
            await allow_job1_upload_finish.wait()
        up_msg = MagicMock(id=7000 + len(uploaded_order))
        up_msg.reply = AsyncMock(return_value=MagicMock(copy=AsyncMock()))
        up_msg.copy = AsyncMock()
        return UploadStageResult(
            telegram=UploadResult(destination="telegram", success=True, state="SUCCESS", message=up_msg, messages=[up_msg]),
            turbo=None,
        )

    async def _fake_send_status(chat_id, *_args, **_kwargs):
        status_id_counter[0] += 1
        m = MagicMock(chat=SimpleNamespace(id=chat_id), id=status_id_counter[0])
        m.delete = AsyncMock()
        return m

    async def _fake_parse(name, *_a, **_kw):
        stem = os.path.splitext(name)[0]
        return f"{stem}_out.mkv", f"{stem}_meta"

    async def _fake_dynthumb(name, *_a, **_kw):
        (tmp_path / "thumb2.jpg").write_bytes(b"thumb-" + name.encode("utf-8"))
        return "Show", "1", None, "GRP"

    patches = [
        patch.object(conf, "LOG_CHANNEL", 0),
        patch.object(conf, "FCHANNEL", 0),
        patch.object(conf, "CACHE_DL", False),
        # This test exercises overlap with sufficient disk headroom; the
        # low-disk path is tested separately with its own disk fixture.
        patch.object(conf, "DISK_MIN_FREE_GB", 2.0),
        patch(
            "bot.workers.auto.transcode.get_disk_guard_status",
            return_value={"free_gb": 100.0, "min_free_gb": 2.0, "ok": True},
        ),
        patch("bot.workers.auto.transcode.get_var", return_value=False),
        patch("bot.workers.auto.transcode.asyncio.sleep", AsyncMock()),
        patch("bot.workers.auto.transcode.tg_gate.send_status_message", side_effect=_fake_send_status),
        patch("bot.workers.auto.transcode.tg_gate.get_cached_user", AsyncMock(return_value=SimpleNamespace(id=123456789, first_name="Owner", mention=lambda **k: "@o"))),
        patch("bot.workers.auto.transcode.tg_gate.safe_edit_message", AsyncMock()),
        patch("bot.workers.auto.transcode.tg_gate.execute", AsyncMock()),
        patch("bot.workers.auto.transcode.downloader", side_effect=_dl_factory),
        patch("bot.workers.auto.transcode.parse", side_effect=_fake_parse),
        patch("bot.workers.auto.transcode.dynamicthumb", side_effect=_fake_dynthumb),
        patch("bot.workers.auto.transcode.pos_in_stm", AsyncMock(return_value=(None, None))),
        patch("bot.workers.auto.transcode.validate_input_file", AsyncMock(return_value=(True, None))),
        patch("bot.workers.auto.transcode.get_file_duration", AsyncMock(return_value=10.0)),
        patch("bot.workers.auto.transcode.validate_output_file", AsyncMock(return_value=(True, None))),
        patch("bot.workers.auto.transcode.custcap", AsyncMock(side_effect=lambda name, *a, **k: f"cap:{name}")),
        patch("bot.workers.auto.transcode.encoder", side_effect=_enc_factory),
        patch("bot.workers.auto.transcode.upload_to_all", side_effect=_fake_upload_to_all),
        patch("bot.workers.auto.transcode.edit_message", AsyncMock()),
        patch("bot.workers.auto.transcode.save2db_queue_and_batches", AsyncMock(return_value=True)),
        patch("bot.workers.auto.transcode.info", AsyncMock(return_value="http://mi")),
        patch("bot.workers.auto.transcode.forward_", AsyncMock()),
        patch("bot.workers.auto.transcode.record_encode_history", AsyncMock()),
        patch("bot.utils.screenshot_utils.generate_screenshots", mock_screens),
        patch("bot.utils.sheet_utils.generate_contact_sheet", mock_sheet),
        patch("bot.utils.sheet_utils.upload_contact_sheet", AsyncMock()),
        patch("bot.workers.uploaders.gallery.upload_screenshot_gallery", AsyncMock(return_value=[])),
        patch("bot.utils.media_profile.probe_media_profile", AsyncMock(return_value={"duration": 30.0})),
    ]

    with contextlib.ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)

        # Stage 2 runs Job 1 and returns immediately after enqueueing Job 1 to Stage 3
        await asyncio.wait_for(transcode.thing(), timeout=10.0)
        await asyncio.wait_for(job1_upload_started.wait(), timeout=2.0)

        assert q1 in upload_pipeline.in_flight_qids
        assert not (tmp_path / "thumb2.jpg").exists(), "thumb2.jpg must be isolated before Job N+1 starts"

        # Next selectable job must be q2, never re-picking q1
        nxt_qid, _ = transcode.get_next_processable_job(_bot.queue)
        assert nxt_qid == q2

        # Stage 2 runs Job 2 concurrently while Job 1 is STILL uploading in Stage 3!
        await asyncio.wait_for(transcode.thing(), timeout=10.0)
        assert job2_encode_while_job1_uploading is True
        assert max_concurrent_encodes == 1

        # Let Job 1 finish uploading -> Job 2 finishes uploading -> Stage 3 drains idle
        allow_job1_upload_finish.set()
        assert await upload_pipeline.wait_until_idle(timeout=5.0) is True

    assert uploaded_order == ["ep1.mkv", "ep2.mkv"]
    assert [os.path.basename(call.kwargs["video_path"]) for call in mock_screens.await_args_list] == ["ep1.mkv", "ep2.mkv"]
    assert [os.path.basename(call.args[0]) for call in mock_sheet.await_args_list] == (["ep1_out.mkv", "ep2_out.mkv"] if want_sheet else [])
    assert all(call.kwargs["prefetched_frames"] is None for call in mock_sheet.await_args_list)
    cache_states = {}
    for call in gate_mock.await_args_list:
        state = call.kwargs["cache_advice"]
        path = os.path.basename(state.output_path)
        assert cache_states.setdefault(path, state) is state
    assert set(cache_states) == {"ep1_out.mkv", "ep2_out.mkv"}
    assert cache_states["ep1_out.mkv"] is not cache_states["ep2_out.mkv"]
    samples = [call for call in gate_mock.await_args_list if call.args[0] == "auto_sample"]
    assert len(samples) == (2 if gallery_recovers or want_sheet else 0)
    retries = [call for call in gate_mock.await_args_list if call.args[0] == "gallery_retry"]
    assert len(retries) == (2 if gallery_recovers else 0)
    assert all(
        call.kwargs["max_wait_s"] == 8.0 and call.kwargs.get("allow_degraded") is True
        for call in retries
    )
    assert q1 not in _bot.queue and q2 not in _bot.queue
    assert not upload_pipeline.in_flight_qids
    assert not (tmp_path / "encode" / "ep1_out.mkv").exists()
    assert not (tmp_path / "encode" / "ep2_out.mkv").exists()
    assert not (tmp_path / "downloads" / "ep1.mkv").exists()
    assert not (tmp_path / "downloads" / "ep2.mkv").exists()
    assert journal_utils.load_valid_checkpoint(q1) is None
    assert journal_utils.load_valid_checkpoint(q2) is None


@pytest.mark.asyncio
async def test_pipeline_maxsize_1_backpressure():
    """Bounded asyncio.Queue(maxsize=1) blocks Job 3 enqueue until Job 1 completes and Job 2 is popped."""
    mgr = UploadPipelineManager(maxsize=1)
    assert mgr.maxsize == 1

    started: dict[str, asyncio.Event] = {k: asyncio.Event() for k in ("j1", "j2", "j3")}
    release: dict[str, asyncio.Event] = {k: asyncio.Event() for k in ("j1", "j2", "j3")}
    completed: list[str] = []

    async def _proc(ctx: UploadJobContext):
        started[ctx.name].set()
        await release[ctx.name].wait()
        completed.append(ctx.name)

    mgr._custom_processor = _proc

    def _mk(name: str, mid: int) -> UploadJobContext:
        return UploadJobContext(
            queue_id=(-1001, mid),
            chat_id=-1001,
            target_chat_id=-1001,
            target_c_id=-1001,
            enc_id=f"-1001:{mid}",
            name=name,
            fname=f"{name}.mkv",
            out=f"encode/{name}.mkv",
        )

    try:
        # Job 1 enters worker immediately
        await mgr.enqueue(_mk("j1", 1))
        await asyncio.wait_for(started["j1"].wait(), timeout=2.0)

        # Job 2 fills the single bounded queue slot (maxsize=1) and returns immediately
        await asyncio.wait_for(mgr.enqueue(_mk("j2", 2)), timeout=1.0)
        assert mgr._queue is not None and mgr._queue.qsize() == 1

        # Job 3 must block due to maxsize=1 backpressure
        j3_task = asyncio.create_task(mgr.enqueue(_mk("j3", 3)))
        await asyncio.sleep(0.05)
        assert not j3_task.done(), "enqueue(j3) must apply backpressure while j1 uploads and j2 occupies maxsize=1 slot"

        # Finish Job 1 -> worker pops Job 2 -> Job 3 enqueue unblocks immediately
        release["j1"].set()
        await asyncio.wait_for(j3_task, timeout=2.0)
        await asyncio.wait_for(started["j2"].wait(), timeout=2.0)

        release["j2"].set()
        await asyncio.wait_for(started["j3"].wait(), timeout=2.0)
        release["j3"].set()

        assert await mgr.wait_until_idle(timeout=2.0) is True
        assert completed == ["j1", "j2", "j3"]
        assert not mgr.in_flight_qids
        assert not mgr.is_active
    finally:
        mgr.reset()


@pytest.mark.asyncio
async def test_low_disk_wait_for_idle_guard_before_stage2_consumes_disk():
    """If free_gb < DISK_MIN_FREE_GB + 1.5 while Stage 3 is active, Stage 2 awaits wait_until_idle()."""
    mgr = UploadPipelineManager(maxsize=1)
    j1_started = asyncio.Event()
    j1_release = asyncio.Event()
    disk_freed = False

    async def _proc(ctx: UploadJobContext):
        nonlocal disk_freed
        j1_started.set()
        await j1_release.wait()
        disk_freed = True

    mgr._custom_processor = _proc
    ctx1 = UploadJobContext(
        queue_id=(-1001, 11),
        chat_id=-1001,
        target_chat_id=-1001,
        target_c_id=-1001,
        enc_id="-1001:11",
        name="big1.mkv",
        fname="big1_out.mkv",
        out="encode/big1_out.mkv",
    )

    def _fake_disk_status(path=".", min_free_gb=2.0):
        return {"free_gb": 5.5 if disk_freed else 3.0, "min_free_gb": min_free_gb, "ok": True}

    try:
        await mgr.enqueue(ctx1)
        await asyncio.wait_for(j1_started.wait(), timeout=2.0)

        # With DISK_MIN_FREE_GB=2.0, required headroom is 3.5 GB; free_gb=3.0 must block until Stage 3 is idle
        guard_task = asyncio.create_task(
            mgr.ensure_disk_headroom(extra_gb=1.5, min_free_gb=2.0, disk_status_fn=_fake_disk_status)
        )
        await asyncio.sleep(0.05)
        assert not guard_task.done(), "Stage 2 must wait for Stage 3 idle when free_gb < DISK_MIN_FREE_GB + 1.5"

        # Once Stage 3 finishes and frees space, guard unblocks and returns True
        j1_release.set()
        waited = await asyncio.wait_for(guard_task, timeout=2.0)
        assert waited is True
        assert disk_freed is True
        assert not mgr.is_active

        # When Stage 3 is idle (or plenty of headroom), ensure_disk_headroom returns False immediately
        waited_again = await mgr.ensure_disk_headroom(extra_gb=1.5, min_free_gb=2.0, disk_status_fn=_fake_disk_status)
        assert waited_again is False
    finally:
        mgr.reset()


@pytest.mark.asyncio
async def test_upload_job_context_immutability_and_einfo_ejob_isolation(tmp_path, monkeypatch):
    """UploadJobContext is frozen and isolated from concurrent Stage 2 mutations to einfo/ejob/conf."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "downloads").mkdir()
    (tmp_path / "encode").mkdir()

    src_file = tmp_path / "downloads" / "job1.mkv"
    out_file = tmp_path / "encode" / "job1_out.mkv"
    src_file.write_bytes(b"1234567890")
    out_file.write_bytes(b"12345")

    orig_meta = {"preset": "anime", "spoiler": True}
    orig_src_meta = {"width": 1920, "height": 1080, "duration": 120.0}
    ctx = UploadJobContext(
        queue_id=(-1001, 201),
        chat_id=-1001,
        target_chat_id=-1001,
        target_c_id=-1001,
        enc_id="-1001:201",
        name="job1.mkv",
        fname="job1_out.mkv",
        out=str(out_file),
        dl_to_clean=str(src_file),
        org_size=10,
        out_size=5,
        meta=orig_meta,
        src_meta=orig_src_meta,
        caption="Frozen Caption Job 1",
        spoiler=True,
        upload_targets=("telegram",),
        nani="ffmpeg -i {} -c:v libx265 {} -y",
        job_preset_name="anime",
        quiet_mode=True,
    )

    # Verify strict immutability
    with pytest.raises(FrozenInstanceError):
        ctx.name = "mutated.mkv"  # type: ignore[misc]
    with pytest.raises(TypeError):
        ctx.meta["preset"] = "hacked"  # type: ignore[index]
    with pytest.raises(TypeError):
        ctx.src_meta["height"] = 480  # type: ignore[index]

    # Mutating source dicts after snapshot cannot affect ctx
    orig_meta["preset"] = "corrupted"
    orig_src_meta["height"] = 360
    assert ctx.meta["preset"] == "anime"
    assert ctx.src_meta["height"] == 1080

    # Set up _bot.queue for q1 and q2, plus active Stage 2 globals representing Job 2!
    q1 = (-1001, 201)
    q2 = (-1001, 202)
    _bot.queue[q1] = _make_queue_entry("job1.mkv")
    _bot.queue[q2] = _make_queue_entry("job2.mkv")

    einfo.queue_id = q2
    einfo.current = "job2_out.mkv"
    einfo._current = "job2.mkv"
    einfo.batch = True
    ejob.busy = True
    ejob.id = "-1001:202"
    ejob.owner_qid = q2

    captured_upload_kwargs: dict = {}
    captured_history_kwargs: dict = {}

    async def _fake_upload(**kwargs):
        captured_upload_kwargs.update(kwargs)
        up = MagicMock(id=888)
        up.reply = AsyncMock()
        up.copy = AsyncMock()
        return UploadStageResult(
            telegram=UploadResult(destination="telegram", success=True, state="SUCCESS", message=up, messages=[up]),
            turbo=None,
        )

    async def _fake_history(**kwargs):
        captured_history_kwargs.update(kwargs)

    with (
        patch.object(conf, "UPLOAD_TARGETS", ["turbo"]),
        patch("bot.workers.auto.transcode.upload_to_all", side_effect=_fake_upload),
        patch("bot.workers.auto.transcode.record_encode_history", side_effect=_fake_history),
        patch("bot.workers.auto.transcode.forward_", AsyncMock()),
        patch("bot.workers.auto.transcode.info", AsyncMock(return_value="http://mi")),
        patch("bot.workers.auto.transcode.save2db_queue_and_batches", AsyncMock(return_value=True)),
        patch("bot.workers.auto.transcode.edit_message", AsyncMock()),
        patch("bot.workers.auto.transcode.tg_gate.safe_edit_message", AsyncMock()),
        patch("bot.workers.auto.transcode.tg_gate.execute", AsyncMock()),
        patch("bot.workers.auto.transcode._update_quiet_dashboard", AsyncMock()),
        patch("bot.utils.media_profile.probe_media_profile", AsyncMock(return_value=None)),
    ):
        await upload_pipeline.enqueue(ctx)
        assert await upload_pipeline.wait_until_idle(timeout=3.0) is True

    # Stage 3 used frozen Job 1 context, NOT mutated conf/einfo/ejob
    assert captured_upload_kwargs["caption"] == "Frozen Caption Job 1"
    assert captured_upload_kwargs["title"] == "job1.mkv"
    assert captured_upload_kwargs["targets"] == ["telegram"]
    assert captured_upload_kwargs["has_spoiler"] is True
    assert captured_history_kwargs["preset"] == "anime"
    assert captured_history_kwargs["codec"] == "libx265"
    assert captured_history_kwargs["timeline_job_id"] == ctx.enc_id

    # Stage 2 globals for Job 2 were NEVER clobbered by Stage 3's skip(q1, touch_ejob=False)
    assert einfo.queue_id == q2
    assert einfo.current == "job2_out.mkv"
    assert einfo.batch is True
    assert ejob.busy is True
    assert ejob.id == "-1001:202"
    assert ejob.owner_qid == q2
    assert q1 not in _bot.queue
    assert q2 in _bot.queue


@pytest.mark.asyncio
async def test_cancel_and_skip_isolate_stage2_from_stage3_and_upload_cancel_button(tmp_path, monkeypatch):
    """/cancel and /skip kill Stage 2 FFmpeg without aborting Stage 3; upload cancel button cancels Stage 3 cleanly."""
    from bot.workers.encoders import encode as enc_mod

    monkeypatch.chdir(tmp_path)
    (tmp_path / "encode").mkdir()
    out1 = tmp_path / "encode" / "stage3_job.mkv"
    out2 = tmp_path / "encode" / "stage2_job.mkv"
    out1.write_bytes(b"encoded-stage3")
    out2.write_bytes(b"partial-stage2")

    q1 = (-1001, 301)
    q2 = (-1001, 302)
    _bot.queue[q1] = _make_queue_entry("stage3_job.mkv")
    _bot.queue[q2] = _make_queue_entry("stage2_job.mkv")

    s3_started = asyncio.Event()
    s3_release = asyncio.Event()

    async def _slow_upload(**kwargs):
        s3_started.set()
        await s3_release.wait()
        # Confirm Stage 3 was NOT marked cancelled by /cancel on Stage 2
        assert kwargs["_id"] not in u_cancelled()
        assert not enc_canceller().get(kwargs["_id"])
        up = MagicMock(id=9901)
        up.reply = AsyncMock()
        up.copy = AsyncMock()
        return UploadStageResult(
            telegram=UploadResult(destination="telegram", success=True, state="SUCCESS", message=up, messages=[up]),
            turbo=None,
        )

    ctx1 = UploadJobContext(
        queue_id=q1,
        chat_id=-1001,
        target_chat_id=-1001,
        target_c_id=-1001,
        enc_id="-1001:301",
        name="stage3_job.mkv",
        fname="stage3_job.mkv",
        out=str(out1),
        org_size=100,
        out_size=14,
        quiet_mode=True,
    )

    # Register a live Stage 2 mock FFmpeg encoder
    fake_proc = MagicMock(pid=99999, returncode=None)
    fake_proc.kill = MagicMock()
    stage2_enc = SimpleNamespace(
        enc_id="-1001:302",
        log_enc_id=None,
        process=fake_proc,
        _is_paused=False,
        _output_file=str(out2),
        _input_file="downloads/stage2_job.mkv",
        resume=MagicMock(),
    )

    with (
        patch("bot.workers.auto.transcode.upload_to_all", side_effect=_slow_upload),
        patch("bot.workers.auto.transcode.record_encode_history", AsyncMock()),
        patch("bot.workers.auto.transcode.forward_", AsyncMock()),
        patch("bot.workers.auto.transcode.info", AsyncMock(return_value=None)),
        patch("bot.workers.auto.transcode.save2db_queue_and_batches", AsyncMock(return_value=True)),
        patch("bot.workers.auto.transcode.edit_message", AsyncMock()),
        patch("bot.workers.auto.transcode.tg_gate.safe_edit_message", AsyncMock()),
        patch("bot.workers.auto.transcode.tg_gate.execute", AsyncMock()),
        patch("bot.workers.auto.transcode._update_quiet_dashboard", AsyncMock()),
        patch("bot.utils.media_profile.probe_media_profile", AsyncMock(return_value=None)),
        patch.object(enc_mod, "get_all_active_encoders", return_value=[stage2_enc]),
        patch("bot.workers.handlers.queue.reply_message", new=AsyncMock()) as rep_mock,
    ):
        await upload_pipeline.enqueue(ctx1)
        await asyncio.wait_for(s3_started.wait(), timeout=2.0)

        ev = _make_owner_event()
        await queue_mod.cancel_active_encode_cmd(ev)

        # Stage 2 encoder was killed & marked cancelled
        assert fake_proc.kill.called or not out2.exists()
        assert enc_canceller().get("-1001:302") == 123456789
        # Stage 3 job was NOT cancelled
        assert "-1001:301" not in u_cancelled()
        assert not enc_canceller().get("-1001:301")
        assert q1 in upload_pipeline.in_flight_qids
        rep_html = rep_mock.await_args.args[1]
        assert "continues uninterrupted" in rep_html

        # Stage 3 finishes uploading Job 1 cleanly
        s3_release.set()
        assert await upload_pipeline.wait_until_idle(timeout=3.0) is True
        assert q1 not in _bot.queue

    # Part B: Upload cancel inline button (`cancel_upload`) cancels Stage 3 Uploader cleanly
    # while leaving an active Stage 2 FFmpeg encoder untouched in _ACTIVE_ENCODERS.
    stage3_uploader = SimpleNamespace(sender=123456789, is_cancelled=False, canceller=None)
    code(stage3_uploader, index="-1001:401")
    fake_proc2 = MagicMock(pid=88888, returncode=None)
    fake_proc2.kill = MagicMock()
    stage2_enc2 = SimpleNamespace(
        enc_id="-1001:402",
        log_enc_id=None,
        process=fake_proc2,
        _is_paused=False,
    )
    enc_mod.register_encoder("-1001:402", stage2_enc2)
    query = SimpleNamespace(
        id="cq_up_cancel",
        from_user=SimpleNamespace(id=123456789),
        message=SimpleNamespace(chat=SimpleNamespace(id=-1001), id=401),
        data="cancel_upload",
        answer=AsyncMock(),
    )
    try:
        with patch("bot.workers.handlers.e_callbacks.safe_callback_answer", AsyncMock()):
            await e_callbacks.upload_button_callback(None, query)
        assert stage3_uploader.is_cancelled is True
        assert "-1001:401" in u_cancelled()
        assert enc_mod.get_active_encoder("-1001:402") is stage2_enc2
        assert not enc_canceller().get("-1001:402")
        assert not fake_proc2.kill.called
    finally:
        enc_mod.unregister_encoder("-1001:402")
        decode("-1001:401", pop=True)
        while "-1001:401" in u_cancelled():
            u_cancelled().remove("-1001:401")
        enc_canceller().pop("-1001:302", None)


@pytest.mark.asyncio
async def test_sigterm_on_termination_preserves_stage3_encoded_checkpoint_and_fast_exit(tmp_path, monkeypatch):
    """SIGTERM (`after.on_termination`) preserves unfinished Stage 3 ENCODED checkpoint + queue + files in <7.5s."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "downloads").mkdir()
    (tmp_path / "encode").mkdir()

    dl_file = tmp_path / "downloads" / "movie.mkv"
    out_file = tmp_path / "encode" / "movie_out.mkv"
    dl_file.write_bytes(b"source-movie-bytes-12345")
    out_file.write_bytes(b"encoded-movie-bytes-67890")

    q1 = (-1001, 501)
    _bot.queue[q1] = _make_queue_entry("movie.mkv")
    tpl_hash = journal_utils.make_template_hash("ffmpeg -i {} -c:v libx265 {} -y")
    journal_utils.record_checkpoint(
        q1,
        "ENCODED",
        pass_index=0,
        dl_path=str(dl_file),
        out_path=str(out_file),
        template_hash=tpl_hash,
    )

    upload_started = asyncio.Event()

    async def _hanging_upload(**_kwargs):
        upload_started.set()
        await asyncio.sleep(60.0)
        return UploadStageResult()

    ctx1 = UploadJobContext(
        queue_id=q1,
        chat_id=-1001,
        target_chat_id=-1001,
        target_c_id=-1001,
        enc_id="-1001:501",
        name="movie.mkv",
        fname="movie_out.mkv",
        out=str(out_file),
        dl_to_clean=str(dl_file),
        template_hash=tpl_hash,
        checkpoint_stage="ENCODED",
        quiet_mode=True,
    )

    orig_term = after_mod._terminating
    orig_sd = _bot.shutting_down
    after_mod._terminating = False
    _bot.shutting_down = False
    m_save2db = AsyncMock()
    m_save_settings = MagicMock()

    try:
        with (
            patch("bot.workers.auto.transcode.upload_to_all", side_effect=_hanging_upload),
            patch("bot.workers.auto.transcode.tg_gate.safe_edit_message", AsyncMock()),
            patch("bot.workers.auto.transcode._update_quiet_dashboard", AsyncMock()),
            patch.object(after_mod, "kill_all_active_encoders", AsyncMock()),
            patch.object(after_mod, "cancel_prefetch"),
            patch.object(after_mod, "cancel_background_tasks", AsyncMock(return_value=0)),
            patch.object(after_mod.tele, "send_message", AsyncMock()),
            patch.object(after_mod.pyro, "stop", AsyncMock()),
            patch.object(after_mod.tele, "disconnect", AsyncMock()),
            patch("bot.utils.db_utils.save2db_queue_and_batches", m_save2db),
            patch("bot.utils.db_utils.save2db2", AsyncMock(return_value=True)),
            patch("bot.workers.handlers.settings.save_settings_store", m_save_settings),
        ):
            await upload_pipeline.enqueue(ctx1)
            await asyncio.wait_for(upload_started.wait(), timeout=2.0)

            t0 = time.monotonic()
            await after_mod.on_termination(exit_process=False)
            elapsed = time.monotonic() - t0

        assert elapsed < 4.5, f"on_termination exceeded budget: {elapsed:.2f}s"
        assert _bot.shutting_down is True
        assert m_save2db.await_count == 1
        m_save_settings.assert_called_once()

        # Unfinished Stage 3 job MUST remain in _bot.queue with files & valid ENCODED checkpoint intact!
        assert q1 in _bot.queue
        assert out_file.exists(), "Encoded output must NOT be deleted on SIGTERM"
        assert dl_file.exists(), "Source file must NOT be deleted on SIGTERM"
        ckpt = journal_utils.load_valid_checkpoint(q1, pass_index=0, template_hash=tpl_hash)
        assert ckpt is not None
        assert ckpt["stage"] == "ENCODED"
        assert os.path.abspath(ckpt["out_path"]) == os.path.abspath(str(out_file))
    finally:
        after_mod._terminating = orig_term
        _bot.shutting_down = orig_sd


@pytest.mark.asyncio
async def test_retryable_vs_permanent_stage3_upload_failure(tmp_path, monkeypatch):
    """Retryable Stage 3 upload failure preserves out + dl + ENCODED checkpoint; permanent cleans up & records failed."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "downloads").mkdir()
    (tmp_path / "encode").mkdir()
    (tmp_path / "temp").mkdir()

    dl1 = tmp_path / "downloads" / "retry_ep.mkv"
    out1 = tmp_path / "encode" / "retry_ep_out.mkv"
    th1 = tmp_path / "temp" / "thumb_up_retry.jpg"
    dl1.write_bytes(b"dl-retry-bytes")
    out1.write_bytes(b"out-retry-bytes")
    th1.write_bytes(b"thumb")

    q1 = (-1001, 601)
    _bot.queue[q1] = _make_queue_entry("retry_ep.mkv")
    journal_utils.record_checkpoint(q1, "ENCODED", pass_index=0, dl_path=str(dl1), out_path=str(out1))

    retry_res = UploadStageResult(
        telegram=UploadResult(destination="telegram", success=False, state="FAILED", error="timeout", retryable=True),
        turbo=None,
    )
    ctx_retry = UploadJobContext(
        queue_id=q1,
        chat_id=-1001,
        target_chat_id=-1001,
        target_c_id=-1001,
        enc_id="-1001:601",
        name="retry_ep.mkv",
        fname="retry_ep_out.mkv",
        out=str(out1),
        dl_to_clean=str(dl1),
        thumb_path=str(th1),
        job_val=_bot.queue[q1],
        quiet_mode=True,
    )

    with (
        patch("bot.workers.auto.transcode.upload_to_all", AsyncMock(return_value=retry_res)),
        patch("bot.workers.auto.transcode.edit_message", AsyncMock()),
        patch("bot.workers.auto.transcode.save2db_queue_and_batches", AsyncMock(return_value=True)),
        patch("bot.workers.auto.transcode._update_quiet_dashboard", AsyncMock()),
    ):
        await upload_pipeline.enqueue(ctx_retry)
        assert await upload_pipeline.wait_until_idle(timeout=3.0) is True

    assert q1 in _bot.queue
    assert q1 not in upload_pipeline.in_flight_qids
    assert out1.exists() and dl1.exists()
    assert not th1.exists()
    assert transcode._job_attempts.get(q1) == 1
    assert journal_utils.load_valid_checkpoint(q1, pass_index=0)["stage"] == "ENCODED"

    # Now permanent failure cleans up out + dl + checkpoint and records failed job
    perm_res = UploadStageResult(
        telegram=UploadResult(destination="telegram", success=False, state="FAILED", error="BadRequest", retryable=False),
        turbo=None,
    )
    with (
        patch("bot.workers.auto.transcode.upload_to_all", AsyncMock(return_value=perm_res)),
        patch("bot.workers.auto.transcode.edit_message", AsyncMock()),
        patch("bot.workers.auto.transcode.save2db_queue_and_batches", AsyncMock(return_value=True)),
        patch("bot.workers.auto.transcode._update_quiet_dashboard", AsyncMock()),
    ):
        await upload_pipeline.enqueue(ctx_retry)
        assert await upload_pipeline.wait_until_idle(timeout=3.0) is True

    assert q1 not in _bot.queue
    assert not out1.exists()
    assert not dl1.exists()
    assert journal_utils.load_valid_checkpoint(q1, pass_index=0) is None
    assert any(fj["queue_id"] == q1 for fj in _bot.failed_jobs)


@pytest.mark.asyncio
async def test_pipeline_overlap_false_preserves_exact_legacy_serial_flow(tmp_path, monkeypatch, healthy_pipeline_disk):
    """When PIPELINE_OVERLAP=False (default), thing() executes upload inline serially without upload_pipeline."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "downloads").mkdir()
    (tmp_path / "encode").mkdir()
    (tmp_path / "ffmpeg.txt").write_text("ffmpeg -i {} -c:v libx265 {} -y\n", encoding="utf-8")

    assert is_pipeline_overlap_enabled() is False

    q1 = (-1001, 701)
    _bot.queue[q1] = _make_queue_entry("serial.mkv")

    dl_mock = MagicMock(is_cancelled=False, download_error=None, path=str(tmp_path / "downloads" / "serial.mkv"))
    dl_mock.un_register = MagicMock()

    async def _dl_start(*_a, **_kw):
        (tmp_path / "downloads" / "serial.mkv").write_bytes(b"serial-input-bytes")
        return dl_mock.path

    dl_mock.start = _dl_start
    dl_mock.clean_download = AsyncMock()

    enc_mock = MagicMock(process=SimpleNamespace(returncode=0), is_cancelled=False, _oom_fallback_used=False)

    async def _enc_start(cmd):
        out_p = cmd[-2] if cmd[-1] == "-y" else cmd[-1]
        with open(out_p, "wb") as fh:
            fh.write(b"serial-out-bytes")

    enc_mock.start = _enc_start
    enc_mock.callback = AsyncMock()
    enc_mock.await_completion = AsyncMock(return_value=(b"", b""))

    upload_finished_inline = False

    async def _serial_upload(**_kwargs):
        nonlocal upload_finished_inline
        upload_finished_inline = True
        up = MagicMock(id=7701)
        up.reply = AsyncMock()
        up.copy = AsyncMock()
        return UploadStageResult(
            telegram=UploadResult(destination="telegram", success=True, state="SUCCESS", message=up, messages=[up]),
            turbo=None,
        )

    enqueue_spy = AsyncMock()
    patches = [
        patch.object(conf, "LOG_CHANNEL", 0),
        patch.object(conf, "FCHANNEL", 0),
        patch.object(conf, "CACHE_DL", False),
        patch.object(upload_pipeline, "enqueue", enqueue_spy),
        patch("bot.workers.auto.transcode.get_var", return_value=False),
        patch("bot.workers.auto.transcode.asyncio.sleep", AsyncMock()),
        patch("bot.workers.auto.transcode.tg_gate.send_status_message", AsyncMock(return_value=MagicMock(chat=SimpleNamespace(id=-1001), id=701, delete=AsyncMock()))),
        patch("bot.workers.auto.transcode.tg_gate.get_cached_user", AsyncMock(return_value=SimpleNamespace(id=123456789, first_name="Owner", mention=lambda **k: "@o"))),
        patch("bot.workers.auto.transcode.tg_gate.safe_edit_message", AsyncMock()),
        patch("bot.workers.auto.transcode.tg_gate.execute", AsyncMock()),
        patch("bot.workers.auto.transcode.downloader", return_value=dl_mock),
        patch("bot.workers.auto.transcode.parse", AsyncMock(return_value=("serial_out.mkv", "serial_meta"))),
        patch("bot.workers.auto.transcode.dynamicthumb", AsyncMock(return_value=("Show", "1", None, "GRP"))),
        patch("bot.workers.auto.transcode.pos_in_stm", AsyncMock(return_value=(None, None))),
        patch("bot.workers.auto.transcode.validate_input_file", AsyncMock(return_value=(True, None))),
        patch("bot.workers.auto.transcode.get_file_duration", AsyncMock(return_value=10.0)),
        patch("bot.workers.auto.transcode.validate_output_file", AsyncMock(return_value=(True, None))),
        patch("bot.workers.auto.transcode.custcap", AsyncMock(return_value="cap")),
        patch("bot.workers.auto.transcode.encoder", return_value=enc_mock),
        patch("bot.workers.auto.transcode.upload_to_all", side_effect=_serial_upload),
        patch("bot.workers.auto.transcode.edit_message", AsyncMock()),
        patch("bot.workers.auto.transcode.save2db_queue_and_batches", AsyncMock(return_value=True)),
        patch("bot.workers.auto.transcode.info", AsyncMock(return_value="http://mi")),
        patch("bot.workers.auto.transcode.forward_", AsyncMock()),
        patch("bot.workers.auto.transcode.record_encode_history", AsyncMock()),
        patch("bot.utils.screenshot_utils.generate_screenshots", AsyncMock(return_value=[])),
        patch("bot.workers.uploaders.gallery.upload_screenshot_gallery", AsyncMock(return_value=[])),
        patch("bot.utils.media_profile.probe_media_profile", AsyncMock(return_value=None)),
    ]

    with contextlib.ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        await transcode.thing()

    assert enqueue_spy.await_count == 0
    assert upload_finished_inline is True
    assert q1 not in _bot.queue
    assert not upload_pipeline.is_active


@pytest.mark.asyncio
async def test_queue_and_prefetch_protect_in_flight_stage3_jobs():
    """In-flight Stage 3 jobs are excluded from get_next_processable_job, PrefetchManager, and /clear."""
    from bot.workers.downloaders import dl_helpers

    q1 = (-1001, 801)
    q2 = (-1001, 802)
    q3 = (-1001, 803)
    _bot.queue[q1] = _make_queue_entry("j1.mkv")
    _bot.queue[q2] = _make_queue_entry("j2.mkv")
    _bot.queue[q3] = _make_queue_entry("j3.mkv")

    upload_pipeline._in_flight_qids.add(q1)
    einfo.queue_id = q2

    # 1. Next processable skips q1
    nxt_qid, _ = transcode.get_next_processable_job(_bot.queue)
    assert nxt_qid == q2

    # 2. /clear 0 cannot delete in-flight Stage 3 job q1
    ev = _make_owner_event()
    await queue_mod.clearqueue(ev, "0", None)
    assert q1 in _bot.queue

    # 3. PrefetchManager (cache_dl) skips q1 (Stage 3) and q2 (Stage 2) and prefetches q3
    prefetched_qids: list = []

    async def _fake_dl2(dl, file_id, target_qid=None, **_kw):
        prefetched_qids.append(target_qid)

    fake_msg3 = SimpleNamespace(empty=False, text=None, video=SimpleNamespace(file_id="fid3", file_size=1024), document=None)
    _bot.queue[q3][1] = (123456789, fake_msg3)

    with (
        patch.object(dl_helpers.prefetch_manager, "has_disk_budget", return_value=True),
        patch.object(dl_helpers, "download2", side_effect=_fake_dl2),
    ):
        await dl_helpers.cache_dl(active_queue_id=q2)

    assert prefetched_qids == [q3]


@pytest.mark.asyncio
async def test_settings_perf_tab_pipeline_overlap_toggle_and_health_telemetry(tmp_path):
    """/settings Perf tab exposes live Pipeline Overlap toggle and /health surfaces Stage 3 Upload Worker status."""
    tmp_settings = str(tmp_path / ".settings.json")
    orig_snap = settings_mod.snapshot_runtime_settings()
    try:
        # Default opt-in is OFF
        assert conf.PIPELINE_OVERLAP is False
        assert is_pipeline_overlap_enabled() is False

        # Perf tab includes Pipeline Overlap toggle button
        html_off, btns_off = settings_mod.render_settings_panel("perf")
        assert "Pipeline Overlap" in html_off
        cb_map_off = {_btn_data(b): _btn_text(b) for row in btns_off for b in row}
        assert "cfg_tog_overlap_perf" in cb_map_off
        assert cb_map_off["cfg_tog_overlap_perf"] == "Pipeline Overlap: OFF"

        # Toggle ON via callback
        with patch("bot.utils.db_utils.schedule_mongo_mirror"):
            toast_on, html_on, btns_on = settings_mod.handle_settings_callback_action(
                "cfg_tog_overlap_perf", settings_path=tmp_settings
            )
        assert "ON" in toast_on
        assert is_pipeline_overlap_enabled() is True
        assert conf.PIPELINE_OVERLAP is True
        cb_map_on = {_btn_data(b): _btn_text(b) for row in (btns_on or []) for b in row}
        assert cb_map_on["cfg_tog_overlap_perf"] == "Pipeline Overlap: ON"
        assert "Pipeline Overlap" in (html_on or "")

        # Export / import roundtrip preserves pipeline_overlap
        snap_on = settings_mod.snapshot_runtime_settings()
        assert snap_on["pipeline_overlap"] is True
        applied, ignored = settings_mod.apply_settings_dict({"pipeline_overlap": False})
        assert "pipeline_overlap" in applied
        assert not ignored
        assert is_pipeline_overlap_enabled() is False

        # /health telemetry: idle vs actively uploading <name>
        snap_idle = telemetry.collect_health_snapshot()
        assert snap_idle["upload_worker"]["state"] == "idle"
        health_idle, _ = telemetry.render_health_card()
        assert "Upload Worker:" in health_idle
        assert "idle" in health_idle

        upload_pipeline._active_ctx = UploadJobContext(
            queue_id=(-1001, 901),
            chat_id=-1001,
            target_chat_id=-1001,
            target_c_id=-1001,
            enc_id="-1001:901",
            name="Movie_S01E01.mkv",
            fname="Movie_S01E01_out.mkv",
            out="encode/Movie_S01E01_out.mkv",
        )
        snap_busy = telemetry.collect_health_snapshot()
        assert snap_busy["upload_worker"]["state"] == "uploading"
        assert snap_busy["upload_worker"]["active_name"] == "Movie_S01E01.mkv"
        health_busy, _ = telemetry.render_health_card()
        assert "Upload Worker:" in health_busy
        assert "uploading Movie_S01E01.mkv" in health_busy
    finally:
        settings_mod.apply_settings_dict(orig_snap)


@pytest.mark.asyncio
async def test_low_disk_guard_end_to_end_in_thing_waits_for_stage3_idle(tmp_path, monkeypatch):
    """End-to-end: transcode.thing() for Job N+1 blocks before download when free_gb < DISK_MIN_FREE_GB + 1.5."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "downloads").mkdir()
    (tmp_path / "encode").mkdir()
    (tmp_path / "temp").mkdir()
    (tmp_path / "ffmpeg.txt").write_text("ffmpeg -i {} -c:v libx265 {} -y\n", encoding="utf-8")

    settings_mod.update_runtime_setting("pipeline_overlap", True, persist=False)
    monkeypatch.setattr(conf, "DISK_MIN_FREE_GB", 2.0)

    q1 = (-1001, 911)
    q2 = (-1001, 912)
    _bot.queue[q1] = _make_queue_entry("disk_ep1.mkv")
    _bot.queue[q2] = _make_queue_entry("disk_ep2.mkv")

    out1 = tmp_path / "encode" / "disk_ep1_out.mkv"
    dl1 = tmp_path / "downloads" / "disk_ep1.mkv"
    out1.write_bytes(b"out1-big")
    dl1.write_bytes(b"dl1-big")

    s3_started = asyncio.Event()
    s3_release = asyncio.Event()
    job2_dl_started = asyncio.Event()

    async def _stage3_upload(**kwargs):
        if kwargs.get("title") == "disk_ep1.mkv":
            s3_started.set()
            await s3_release.wait()
        up = MagicMock(id=9111)
        up.reply = AsyncMock()
        up.copy = AsyncMock()
        return UploadStageResult(
            telegram=UploadResult(destination="telegram", success=True, state="SUCCESS", message=up, messages=[up]),
            turbo=None,
        )

    def _disk_status(path=".", min_free_gb=2.0):
        # Tight disk while out1 exists (< 2.0 + 1.5 = 3.5 GB), healthy once Stage 3 deletes out1
        free_gb = 2.8 if out1.exists() else 6.0
        return {"free_gb": free_gb, "min_free_gb": min_free_gb, "ok": free_gb >= min_free_gb}

    def _dl_factory(*_a, **_kw):
        dl_obj = MagicMock(is_cancelled=False, download_error=None, path=None)
        dl_obj.un_register = MagicMock()

        async def _start(name, *_args, **_kwargs):
            job2_dl_started.set()
            p = str(tmp_path / "downloads" / name)
            with open(p, "wb") as fh:
                fh.write(b"dl2-bytes")
            dl_obj.path = p
            return p

        dl_obj.start = _start
        dl_obj.clean_download = AsyncMock()
        return dl_obj

    enc_mock = MagicMock(process=SimpleNamespace(returncode=0), is_cancelled=False, _oom_fallback_used=False)

    async def _enc_start(cmd):
        out_p = cmd[-2] if cmd[-1] == "-y" else cmd[-1]
        with open(out_p, "wb") as fh:
            fh.write(b"enc2-bytes")

    enc_mock.start = _enc_start
    enc_mock.callback = AsyncMock()
    enc_mock.await_completion = AsyncMock(return_value=(b"", b""))

    ctx1 = UploadJobContext(
        queue_id=q1,
        chat_id=-1001,
        target_chat_id=-1001,
        target_c_id=-1001,
        enc_id="-1001:911",
        name="disk_ep1.mkv",
        fname="disk_ep1_out.mkv",
        out=str(out1),
        dl_to_clean=str(dl1),
        org_size=7,
        out_size=8,
        quiet_mode=True,
    )

    patches = [
        patch.object(conf, "LOG_CHANNEL", 0),
        patch.object(conf, "FCHANNEL", 0),
        patch.object(conf, "CACHE_DL", False),
        patch("bot.workers.auto.transcode.get_disk_guard_status", side_effect=_disk_status),
        patch("bot.workers.auto.transcode.get_var", return_value=False),
        patch("bot.workers.auto.transcode.asyncio.sleep", AsyncMock()),
        patch("bot.workers.auto.transcode.tg_gate.send_status_message", AsyncMock(return_value=MagicMock(chat=SimpleNamespace(id=-1001), id=912, delete=AsyncMock()))),
        patch("bot.workers.auto.transcode.tg_gate.get_cached_user", AsyncMock(return_value=SimpleNamespace(id=123456789, first_name="Owner", mention=lambda **k: "@o"))),
        patch("bot.workers.auto.transcode.tg_gate.safe_edit_message", AsyncMock()),
        patch("bot.workers.auto.transcode.tg_gate.execute", AsyncMock()),
        patch("bot.workers.auto.transcode.downloader", side_effect=_dl_factory),
        patch("bot.workers.auto.transcode.parse", AsyncMock(return_value=("disk_ep2_out.mkv", "m2"))),
        patch("bot.workers.auto.transcode.dynamicthumb", AsyncMock(return_value=("Show", "2", None, "GRP"))),
        patch("bot.workers.auto.transcode.pos_in_stm", AsyncMock(return_value=(None, None))),
        patch("bot.workers.auto.transcode.validate_input_file", AsyncMock(return_value=(True, None))),
        patch("bot.workers.auto.transcode.get_file_duration", AsyncMock(return_value=10.0)),
        patch("bot.workers.auto.transcode.validate_output_file", AsyncMock(return_value=(True, None))),
        patch("bot.workers.auto.transcode.custcap", AsyncMock(return_value="cap2")),
        patch("bot.workers.auto.transcode.encoder", return_value=enc_mock),
        patch("bot.workers.auto.transcode.upload_to_all", side_effect=_stage3_upload),
        patch("bot.workers.auto.transcode.edit_message", AsyncMock()),
        patch("bot.workers.auto.transcode.save2db_queue_and_batches", AsyncMock(return_value=True)),
        patch("bot.workers.auto.transcode.info", AsyncMock(return_value="http://mi")),
        patch("bot.workers.auto.transcode.forward_", AsyncMock()),
        patch("bot.workers.auto.transcode.record_encode_history", AsyncMock()),
        patch("bot.workers.auto.transcode._update_quiet_dashboard", AsyncMock()),
        patch("bot.utils.screenshot_utils.generate_screenshots", AsyncMock(return_value=[])),
        patch("bot.workers.uploaders.gallery.upload_screenshot_gallery", AsyncMock(return_value=[])),
        patch("bot.utils.media_profile.probe_media_profile", AsyncMock(return_value=None)),
    ]

    with contextlib.ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        await upload_pipeline.enqueue(ctx1)
        await asyncio.wait_for(s3_started.wait(), timeout=2.0)

        job2_task = asyncio.create_task(transcode.thing())
        await asyncio.sleep(0.05)
        assert not job2_dl_started.is_set(), "Job 2 download must wait until Stage 3 frees disk"
        assert not job2_task.done()

        s3_release.set()
        await asyncio.wait_for(job2_task, timeout=3.0)
        assert job2_dl_started.is_set()
        assert await upload_pipeline.wait_until_idle(timeout=3.0) is True
        assert not out1.exists()
        assert q1 not in _bot.queue and q2 not in _bot.queue


@pytest.mark.asyncio
async def test_multipass_pass1_stays_serial_when_overlap_enabled(tmp_path, monkeypatch, healthy_pipeline_disk):
    """Multi-pass Pass 1 (ejob.jobs() == 2) stays serial even when PIPELINE_OVERLAP=True."""
    from bot import ffmpeg_file, ffmpeg_file2

    monkeypatch.chdir(tmp_path)
    (tmp_path / "downloads").mkdir()
    (tmp_path / "encode").mkdir()
    (tmp_path / ffmpeg_file).write_text("ffmpeg -i {} -c:v libx265 {} -y\n", encoding="utf-8")
    (tmp_path / ffmpeg_file2).write_text("ffmpeg -i {} -c:v libsvtav1 {} -y\n", encoding="utf-8")
    ejob.reset(force=True)

    settings_mod.update_runtime_setting("pipeline_overlap", True, persist=False)

    q1 = (-1001, 921)
    _bot.queue[q1] = _make_queue_entry("mp_ep1.mkv")

    dl_mock = MagicMock(is_cancelled=False, download_error=None, path=str(tmp_path / "downloads" / "mp_ep1.mkv"))
    dl_mock.un_register = MagicMock()

    async def _dl_start(*_a, **_kw):
        (tmp_path / "downloads" / "mp_ep1.mkv").write_bytes(b"mp-input-bytes")
        return dl_mock.path

    dl_mock.start = _dl_start
    dl_mock.clean_download = AsyncMock()

    enc_mock = MagicMock(process=SimpleNamespace(returncode=0), is_cancelled=False, _oom_fallback_used=False)

    async def _enc_start(cmd):
        out_p = cmd[-2] if cmd[-1] == "-y" else cmd[-1]
        with open(out_p, "wb") as fh:
            fh.write(b"mp-out-bytes")

    enc_mock.start = _enc_start
    enc_mock.callback = AsyncMock()
    enc_mock.await_completion = AsyncMock(return_value=(b"", b""))

    up_msg = MagicMock(id=9211)
    up_msg.reply = AsyncMock()
    up_msg.copy = AsyncMock()
    up_res = UploadStageResult(
        telegram=UploadResult(destination="telegram", success=True, state="SUCCESS", message=up_msg, messages=[up_msg]),
        turbo=None,
    )
    enqueue_spy = AsyncMock()

    patches = [
        patch.object(conf, "LOG_CHANNEL", 0),
        patch.object(conf, "FCHANNEL", 0),
        patch.object(conf, "CACHE_DL", False),
        patch.object(upload_pipeline, "enqueue", enqueue_spy),
        patch("bot.workers.auto.transcode.get_var", return_value=False),
        patch("bot.workers.auto.transcode.asyncio.sleep", AsyncMock()),
        patch("bot.workers.auto.transcode.tg_gate.send_status_message", AsyncMock(return_value=MagicMock(chat=SimpleNamespace(id=-1001), id=921, delete=AsyncMock()))),
        patch("bot.workers.auto.transcode.tg_gate.get_cached_user", AsyncMock(return_value=SimpleNamespace(id=123456789, first_name="Owner", mention=lambda **k: "@o"))),
        patch("bot.workers.auto.transcode.tg_gate.safe_edit_message", AsyncMock()),
        patch("bot.workers.auto.transcode.tg_gate.execute", AsyncMock()),
        patch("bot.workers.auto.transcode.downloader", return_value=dl_mock),
        patch("bot.workers.auto.transcode.parse", AsyncMock(return_value=("mp_ep1_p1.mkv", "meta"))),
        patch("bot.workers.auto.transcode.dynamicthumb", AsyncMock(return_value=("Show", "1", None, "GRP"))),
        patch("bot.workers.auto.transcode.pos_in_stm", AsyncMock(return_value=(None, None))),
        patch("bot.workers.auto.transcode.validate_input_file", AsyncMock(return_value=(True, None))),
        patch("bot.workers.auto.transcode.get_file_duration", AsyncMock(return_value=10.0)),
        patch("bot.workers.auto.transcode.validate_output_file", AsyncMock(return_value=(True, None))),
        patch("bot.workers.auto.transcode.custcap", AsyncMock(return_value="cap")),
        patch("bot.workers.auto.transcode.encoder", return_value=enc_mock),
        patch("bot.workers.auto.transcode.upload_to_all", AsyncMock(return_value=up_res)),
        patch("bot.workers.auto.transcode.edit_message", AsyncMock()),
        patch("bot.workers.auto.transcode.save2db_queue_and_batches", AsyncMock(return_value=True)),
        patch("bot.workers.auto.transcode.info", AsyncMock(return_value="http://mi")),
        patch("bot.workers.auto.transcode.forward_", AsyncMock()),
        patch("bot.workers.auto.transcode.record_encode_history", AsyncMock()),
        patch("bot.utils.screenshot_utils.generate_screenshots", AsyncMock(return_value=[])),
        patch("bot.workers.uploaders.gallery.upload_screenshot_gallery", AsyncMock(return_value=[])),
        patch("bot.utils.media_profile.probe_media_profile", AsyncMock(return_value=None)),
    ]

    with contextlib.ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        await transcode.thing()

    assert enqueue_spy.await_count == 0, "Pass 1 of a 2-pass job must stay serial"
    assert q1 in _bot.queue, "Queue item must remain for Pass 2"
    assert ejob.jobs() == 1, "Pass 2 should now remain pending on ejob"


@pytest.mark.asyncio
async def test_stage3_cancelled_result_cleans_up_and_sigterm_preserves_both_active_and_queued(tmp_path, monkeypatch):
    """Cancelled Stage 3 upload removes only that job cleanly; SIGTERM preserves BOTH active & buffered Stage 3 checkpoints."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "downloads").mkdir()
    (tmp_path / "encode").mkdir()
    (tmp_path / "temp").mkdir()

    # Part A: Stage 3 CANCELLED result removes q_can + files while leaving Stage 2 ejob untouched
    q_can = (-1001, 931)
    q_s2 = (-1001, 932)
    _bot.queue[q_can] = _make_queue_entry("cancel_me.mkv")
    _bot.queue[q_s2] = _make_queue_entry("stage2_keep.mkv")
    dl_c = tmp_path / "downloads" / "cancel_me.mkv"
    out_c = tmp_path / "encode" / "cancel_me_out.mkv"
    th_c = tmp_path / "temp" / "thumb_up_c.jpg"
    dl_c.write_bytes(b"dl")
    out_c.write_bytes(b"out")
    th_c.write_bytes(b"th")
    journal_utils.record_checkpoint(q_can, "ENCODED", dl_path=str(dl_c), out_path=str(out_c))

    ejob.busy = True
    ejob.owner_qid = q_s2
    einfo.queue_id = q_s2

    cancel_res = UploadStageResult(
        telegram=UploadResult(destination="telegram", success=False, state="CANCELLED", error="Upload was cancelled", retryable=False),
        turbo=None,
    )
    ctx_c = UploadJobContext(
        queue_id=q_can,
        chat_id=-1001,
        target_chat_id=-1001,
        target_c_id=-1001,
        enc_id="-1001:931",
        name="cancel_me.mkv",
        fname="cancel_me_out.mkv",
        out=str(out_c),
        dl_to_clean=str(dl_c),
        thumb_path=str(th_c),
        quiet_mode=True,
    )

    with (
        patch("bot.workers.auto.transcode.upload_to_all", AsyncMock(return_value=cancel_res)),
        patch("bot.workers.auto.transcode.edit_message", AsyncMock()),
        patch("bot.workers.auto.transcode.save2db_queue_and_batches", AsyncMock(return_value=True)),
        patch("bot.workers.auto.transcode._update_quiet_dashboard", AsyncMock()),
    ):
        await upload_pipeline.enqueue(ctx_c)
        assert await upload_pipeline.wait_until_idle(timeout=3.0) is True

    assert q_can not in _bot.queue
    assert q_s2 in _bot.queue
    assert not out_c.exists() and not dl_c.exists() and not th_c.exists()
    assert journal_utils.load_valid_checkpoint(q_can) is None
    assert ejob.owner_qid == q_s2 and einfo.queue_id == q_s2

    # Part B: SIGTERM preserves BOTH active Stage 3 job AND buffered maxsize=1 queued Stage 3 job
    q_a = (-1001, 941)
    q_b = (-1001, 942)
    _bot.queue[q_a] = _make_queue_entry("a.mkv")
    _bot.queue[q_b] = _make_queue_entry("b.mkv")
    dl_a = tmp_path / "downloads" / "a.mkv"
    out_a = tmp_path / "encode" / "a_out.mkv"
    dl_b = tmp_path / "downloads" / "b.mkv"
    out_b = tmp_path / "encode" / "b_out.mkv"
    cover_a = tmp_path / "temp" / "poster_a.jpg"
    cover_b = tmp_path / "temp" / "poster_b.jpg"
    for fp in (dl_a, out_a, dl_b, out_b, cover_a, cover_b):
        fp.write_bytes(b"payload-bytes")

    a_started = asyncio.Event()

    async def _block_a(**_kw):
        a_started.set()
        await asyncio.sleep(60.0)
        return UploadStageResult()

    ctx_a = UploadJobContext(
        queue_id=q_a,
        chat_id=-1001,
        target_chat_id=-1001,
        target_c_id=-1001,
        enc_id="-1001:941",
        name="a.mkv",
        fname="a_out.mkv",
        out=str(out_a),
        video_cover_override=str(cover_a),
        dl_to_clean=str(dl_a),
        quiet_mode=True,
    )
    ctx_b = UploadJobContext(
        queue_id=q_b,
        chat_id=-1001,
        target_chat_id=-1001,
        target_c_id=-1001,
        enc_id="-1001:942",
        name="b.mkv",
        fname="b_out.mkv",
        out=str(out_b),
        video_cover_override=str(cover_b),
        dl_to_clean=str(dl_b),
        quiet_mode=True,
    )

    with (
        patch("bot.workers.auto.transcode.upload_to_all", side_effect=_block_a),
        patch("bot.workers.auto.transcode._update_quiet_dashboard", AsyncMock()),
    ):
        await upload_pipeline.enqueue(ctx_a)
        await asyncio.wait_for(a_started.wait(), timeout=2.0)
        await upload_pipeline.enqueue(ctx_b)
        await upload_pipeline.shutdown(timeout=1.0, preserve_checkpoints=True)

    assert not cover_a.exists() and not cover_b.exists()
    assert q_a in _bot.queue and q_b in _bot.queue
    assert out_a.exists() and dl_a.exists() and out_b.exists() and dl_b.exists()
    assert journal_utils.load_valid_checkpoint(q_a)["stage"] == "ENCODED"
    assert journal_utils.load_valid_checkpoint(q_b)["stage"] == "ENCODED"


@pytest.mark.asyncio
async def test_same_filename_dl_and_out_path_collision_waits_for_stage3_idle(tmp_path, monkeypatch):
    """Job N+1 sharing the same dl or out path as an active Stage 3 job waits for Stage 3 idle before touching disk."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "downloads").mkdir()
    (tmp_path / "encode").mkdir()
    (tmp_path / "temp").mkdir()
    (tmp_path / "ffmpeg.txt").write_text("ffmpeg -i {} -c:v libx265 {} -y\n", encoding="utf-8")

    settings_mod.update_runtime_setting("pipeline_overlap", True, persist=False)

    q1 = (-1001, 951)
    q2 = (-1001, 952)
    _bot.queue[q1] = _make_queue_entry("video.mp4")
    _bot.queue[q2] = _make_queue_entry("video.mp4")

    dl1 = tmp_path / "downloads" / "video.mp4"
    out1 = tmp_path / "encode" / "video_out.mkv"
    dl1.write_bytes(b"job1-src-bytes")
    out1.write_bytes(b"job1-out-bytes")

    s3_started = asyncio.Event()
    s3_release = asyncio.Event()
    job2_dl_started = asyncio.Event()

    async def _stage3_upload(**kwargs):
        if kwargs.get("_id") == "-1001:951":
            s3_started.set()
            await s3_release.wait()
            # Ensure Job 1's output file was NOT overwritten by Job 2 while uploading!
            assert out1.read_bytes() == b"job1-out-bytes"
        up = MagicMock(id=9510)
        up.reply = AsyncMock()
        up.copy = AsyncMock()
        return UploadStageResult(
            telegram=UploadResult(destination="telegram", success=True, state="SUCCESS", message=up, messages=[up]),
            turbo=None,
        )

    def _dl_factory(*_a, **_kw):
        dl_obj = MagicMock(is_cancelled=False, download_error=None, path=None)
        dl_obj.un_register = MagicMock()

        async def _start(name, *_args, **_kwargs):
            job2_dl_started.set()
            p = str(tmp_path / "downloads" / name)
            with open(p, "wb") as fh:
                fh.write(b"job2-src-bytes")
            dl_obj.path = p
            return p

        async def _clean():
            if dl_obj.path and os.path.exists(dl_obj.path):
                os.remove(dl_obj.path)

        dl_obj.start = _start
        dl_obj.clean_download = _clean
        return dl_obj

    enc_mock = MagicMock(process=SimpleNamespace(returncode=0), is_cancelled=False, _oom_fallback_used=False)

    async def _enc_start(cmd):
        out_p = cmd[-2] if cmd[-1] == "-y" else cmd[-1]
        with open(out_p, "wb") as fh:
            fh.write(b"job2-out-bytes")

    enc_mock.start = _enc_start
    enc_mock.callback = AsyncMock()
    enc_mock.await_completion = AsyncMock(return_value=(b"", b""))

    ctx1 = UploadJobContext(
        queue_id=q1,
        chat_id=-1001,
        target_chat_id=-1001,
        target_c_id=-1001,
        enc_id="-1001:951",
        name="video.mp4",
        fname="video_out.mkv",
        out=str(out1),
        dl_to_clean=str(dl1),
        org_size=14,
        out_size=14,
        quiet_mode=True,
    )

    patches = [
        patch.object(conf, "LOG_CHANNEL", 0),
        patch.object(conf, "FCHANNEL", 0),
        patch.object(conf, "CACHE_DL", False),
        patch("bot.workers.auto.transcode.get_disk_guard_status", return_value={"free_gb": 20.0, "min_free_gb": 2.0, "ok": True}),
        patch("bot.workers.auto.transcode.get_var", return_value=False),
        patch("bot.workers.auto.transcode.asyncio.sleep", AsyncMock()),
        patch("bot.workers.auto.transcode.tg_gate.send_status_message", AsyncMock(return_value=MagicMock(chat=SimpleNamespace(id=-1001), id=952, delete=AsyncMock()))),
        patch("bot.workers.auto.transcode.tg_gate.get_cached_user", AsyncMock(return_value=SimpleNamespace(id=123456789, first_name="Owner", mention=lambda **k: "@o"))),
        patch("bot.workers.auto.transcode.tg_gate.safe_edit_message", AsyncMock()),
        patch("bot.workers.auto.transcode.tg_gate.execute", AsyncMock()),
        patch("bot.workers.auto.transcode.downloader", side_effect=_dl_factory),
        patch("bot.workers.auto.transcode.parse", AsyncMock(return_value=("video_out.mkv", "m2"))),
        patch("bot.workers.auto.transcode.dynamicthumb", AsyncMock(return_value=("Show", "2", None, "GRP"))),
        patch("bot.workers.auto.transcode.pos_in_stm", AsyncMock(return_value=(None, None))),
        patch("bot.workers.auto.transcode.validate_input_file", AsyncMock(return_value=(True, None))),
        patch("bot.workers.auto.transcode.get_file_duration", AsyncMock(return_value=10.0)),
        patch("bot.workers.auto.transcode.validate_output_file", AsyncMock(return_value=(True, None))),
        patch("bot.workers.auto.transcode.custcap", AsyncMock(return_value="cap2")),
        patch("bot.workers.auto.transcode.encoder", return_value=enc_mock),
        patch("bot.workers.auto.transcode.upload_to_all", side_effect=_stage3_upload),
        patch("bot.workers.auto.transcode.edit_message", AsyncMock()),
        patch("bot.workers.auto.transcode.save2db_queue_and_batches", AsyncMock(return_value=True)),
        patch("bot.workers.auto.transcode.info", AsyncMock(return_value="http://mi")),
        patch("bot.workers.auto.transcode.forward_", AsyncMock()),
        patch("bot.workers.auto.transcode.record_encode_history", AsyncMock()),
        patch("bot.workers.auto.transcode._update_quiet_dashboard", AsyncMock()),
        patch("bot.utils.screenshot_utils.generate_screenshots", AsyncMock(return_value=[])),
        patch("bot.workers.uploaders.gallery.upload_screenshot_gallery", AsyncMock(return_value=[])),
        patch("bot.utils.media_profile.probe_media_profile", AsyncMock(return_value=None)),
    ]

    with contextlib.ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        await upload_pipeline.enqueue(ctx1)
        await asyncio.wait_for(s3_started.wait(), timeout=2.0)

        # Direct unit checks on has_path_conflict
        assert upload_pipeline.has_path_conflict(str(dl1)) is True
        assert upload_pipeline.has_path_conflict(str(out1)) is True
        assert upload_pipeline.has_path_conflict(str(tmp_path / "downloads" / "other.mp4")) is False

        # Job 2 shares downloads/video.mp4 and encode/video_out.mkv -> must wait before downloading
        job2_task = asyncio.create_task(transcode.thing())
        await asyncio.sleep(0.05)
        assert not job2_dl_started.is_set(), "Stage 2 must wait on same-filename dl/out path collision"

        s3_release.set()
        await asyncio.wait_for(job2_task, timeout=3.0)
        assert job2_dl_started.is_set()
        assert await upload_pipeline.wait_until_idle(timeout=3.0) is True
        assert q1 not in _bot.queue and q2 not in _bot.queue


@pytest.mark.asyncio
async def test_sigterm_race_before_and_during_enqueue_preserves_out_and_cleans_thumb(tmp_path, monkeypatch, healthy_pipeline_disk):
    """SIGTERM firing right before or during backpressured enqueue() preserves out+dl+ENCODED checkpoint and cleans thumb."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "downloads").mkdir()
    (tmp_path / "encode").mkdir()
    (tmp_path / "temp").mkdir()
    (tmp_path / "ffmpeg.txt").write_text("ffmpeg -i {} -c:v libx265 {} -y\n", encoding="utf-8")

    settings_mod.update_runtime_setting("pipeline_overlap", True, persist=False)

    # Part A: SIGTERM triggers begin_shutdown() right before upload_pipeline.enqueue(ctx) inside thing()
    q1 = (-1001, 961)
    _bot.queue[q1] = _make_queue_entry("race_ep1.mkv")
    dl1 = tmp_path / "downloads" / "race_ep1.mkv"
    out1 = tmp_path / "encode" / "race_ep1_out.mkv"

    dl_mock = MagicMock(is_cancelled=False, download_error=None, path=str(dl1))
    dl_mock.un_register = MagicMock()

    async def _dl_start(*_a, **_kw):
        dl1.write_bytes(b"race-dl-bytes")
        return str(dl1)

    dl_mock.start = _dl_start
    dl_mock.clean_download = AsyncMock()

    enc_mock = MagicMock(process=SimpleNamespace(returncode=0), is_cancelled=False, _oom_fallback_used=False)

    async def _enc_start(cmd):
        out_p = cmd[-2] if cmd[-1] == "-y" else cmd[-1]
        with open(out_p, "wb") as fh:
            fh.write(b"race-out-bytes")

    enc_mock.start = _enc_start
    enc_mock.callback = AsyncMock()
    enc_mock.await_completion = AsyncMock(return_value=(b"", b""))

    async def _dynthumb(*_a, **_kw):
        (tmp_path / "thumb2.jpg").write_bytes(b"thumb-bytes")
        return "Show", "1", None, "GRP"

    async def _custcap_triggers_shutdown(*_a, **_kw):
        # Simulate SIGTERM calling begin_shutdown() right before enqueue() runs
        upload_pipeline.begin_shutdown()
        return "cap"

    patches = [
        patch.object(conf, "LOG_CHANNEL", 0),
        patch.object(conf, "FCHANNEL", 0),
        patch.object(conf, "CACHE_DL", False),
        patch("bot.workers.auto.transcode.get_var", return_value=False),
        patch("bot.workers.auto.transcode.asyncio.sleep", AsyncMock()),
        patch("bot.workers.auto.transcode.tg_gate.send_status_message", AsyncMock(return_value=MagicMock(chat=SimpleNamespace(id=-1001), id=961, delete=AsyncMock()))),
        patch("bot.workers.auto.transcode.tg_gate.get_cached_user", AsyncMock(return_value=SimpleNamespace(id=123456789, first_name="Owner", mention=lambda **k: "@o"))),
        patch("bot.workers.auto.transcode.tg_gate.safe_edit_message", AsyncMock()),
        patch("bot.workers.auto.transcode.tg_gate.execute", AsyncMock()),
        patch("bot.workers.auto.transcode.downloader", return_value=dl_mock),
        patch("bot.workers.auto.transcode.parse", AsyncMock(return_value=("race_ep1_out.mkv", "m"))),
        patch("bot.workers.auto.transcode.dynamicthumb", side_effect=_dynthumb),
        patch("bot.workers.auto.transcode.pos_in_stm", AsyncMock(return_value=(None, None))),
        patch("bot.workers.auto.transcode.validate_input_file", AsyncMock(return_value=(True, None))),
        patch("bot.workers.auto.transcode.get_file_duration", AsyncMock(return_value=10.0)),
        patch("bot.workers.auto.transcode.validate_output_file", AsyncMock(return_value=(True, None))),
        patch("bot.workers.auto.transcode.custcap", side_effect=_custcap_triggers_shutdown),
        patch("bot.workers.auto.transcode.encoder", return_value=enc_mock),
        patch("bot.workers.auto.transcode.edit_message", AsyncMock()),
        patch("bot.workers.auto.transcode.save2db_queue_and_batches", AsyncMock(return_value=True)),
    ]

    with contextlib.ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        await transcode.thing()

    # Completed encode & checkpoint MUST survive; isolated thumb MUST be cleaned!
    assert q1 in _bot.queue
    assert out1.exists(), "Finished encoded output must NOT be deleted when shutdown races enqueue()"
    assert dl1.exists(), "Source file must NOT be deleted when shutdown races enqueue()"
    assert journal_utils.load_valid_checkpoint(q1)["stage"] == "ENCODED"
    assert list((tmp_path / "temp").glob("thumb_up_*.jpg")) == []

    # Part B: shutdown() while a 3rd enqueue() is suspended on maxsize=1 backpressure rolls back cleanly
    mgr = UploadPipelineManager(maxsize=1)
    s1 = asyncio.Event()

    async def _hang(_ctx):
        s1.set()
        await asyncio.sleep(60.0)

    mgr._custom_processor = _hang

    q_a, q_b, q_c = (-1001, 971), (-1001, 972), (-1001, 973)
    ctxs = []
    thumbs = []
    for qid, tag in ((q_a, "a"), (q_b, "b"), (q_c, "c")):
        _bot.queue[qid] = _make_queue_entry(f"{tag}.mkv")
        dlp = tmp_path / "downloads" / f"{tag}.mkv"
        outp = tmp_path / "encode" / f"{tag}_out.mkv"
        thp = tmp_path / "temp" / f"thumb_up_{tag}.jpg"
        dlp.write_bytes(b"dl")
        outp.write_bytes(b"out")
        thp.write_bytes(b"th")
        thumbs.append(thp)
        ctxs.append(
            UploadJobContext(
                queue_id=qid,
                chat_id=-1001,
                target_chat_id=-1001,
                target_c_id=-1001,
                enc_id=f"-1001:{qid[1]}",
                name=f"{tag}.mkv",
                fname=f"{tag}_out.mkv",
                out=str(outp),
                dl_to_clean=str(dlp),
                thumb_path=str(thp),
            )
        )

    try:
        await mgr.enqueue(ctxs[0])
        await asyncio.wait_for(s1.wait(), timeout=2.0)
        await mgr.enqueue(ctxs[1])
        putter_task = asyncio.create_task(mgr.enqueue(ctxs[2]))
        await asyncio.sleep(0.05)
        assert not putter_task.done()

        await mgr.shutdown(timeout=1.0, preserve_checkpoints=True)

        with pytest.raises(pipeline_mod.PipelineShuttingDownError):
            await asyncio.wait_for(putter_task, timeout=1.0)

        assert mgr._queue is not None and mgr._queue.empty()
        assert not mgr.in_flight_qids
        assert not mgr.is_active
        # Active & queued Stage 3 isolated thumbs were cleaned on shutdown (no temp leak)
        assert not thumbs[0].exists()
        assert not thumbs[1].exists()
        # All 3 jobs retained valid ENCODED checkpoints
        for qid in (q_a, q_b, q_c):
            assert journal_utils.load_valid_checkpoint(qid)["stage"] == "ENCODED"
    finally:
        mgr.reset()


@pytest.mark.parametrize("terminate", [False, True])
async def test_late_stage3_exit_reconciles_owned_work(tmp_path, terminate):
    mgr = UploadPipelineManager()
    started, gate = asyncio.Event(), asyncio.Event()
    processed = []

    async def process(ctx):
        if ctx.queue_id == 1:
            started.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                await gate.wait()
                raise
        processed.append(ctx.queue_id)

    def job(i):
        thumb = tmp_path / str(i)
        thumb.touch()
        return UploadJobContext(queue_id=i, chat_id=1, target_chat_id=1, target_c_id=1,
                                enc_id=str(i), name="video", fname="file", out="out", thumb_path=str(thumb))

    mgr._custom_processor = process
    await mgr.enqueue(job(1))
    await started.wait()
    await mgr.enqueue(job(2))
    assert not await (mgr.shutdown if terminate else mgr.cancel_all)(timeout=.05)
    assert mgr.is_active and (tmp_path / "2").exists()
    gate.set()
    assert await mgr.wait_until_idle(timeout=.7)
    assert not mgr.in_flight_qids and not list(tmp_path.iterdir())
    if terminate:
        with pytest.raises(pipeline_mod.PipelineShuttingDownError):
            await mgr.enqueue(job(3))
    else:
        await mgr.enqueue(job(3))
        assert await mgr.wait_until_idle(timeout=.7)
        assert processed == [3]
    await mgr.shutdown()


@pytest.mark.parametrize("serial", [False, True])
async def test_stage3_factory_cancel(serial, recwarn):
    import gc
    entered = asyncio.Event()
    calls = []

    async def work():
        calls.append(1)
        entered.set()
        await asyncio.Future()

    task = asyncio.create_task(pipeline_mod.run_post_tasks([work] * 4, serial))
    await entered.wait()
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    gc.collect()
    assert len(calls) == (1 if serial else 4)
    assert not [w for w in recwarn if "never awaited" in str(w.message)]
