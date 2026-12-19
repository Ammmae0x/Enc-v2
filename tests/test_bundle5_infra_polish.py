"""Comprehensive tests for Bundle 5 fixes (F42, F47, F50-F53, F61-F69, U8)."""

from __future__ import annotations

import asyncio
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiohttp import web

from bot.config import _bot, conf

# ======================================================================
# F42: Container/Railway detection & graceful /nuke termination
# ======================================================================


def test_f42_detect_container_or_railway(monkeypatch):
    from bot.startup import before

    monkeypatch.delenv("RAILWAY_ENVIRONMENT", raising=False)
    monkeypatch.delenv("RAILWAY_PROJECT_ID", raising=False)
    monkeypatch.setattr(before.os.path, "exists", lambda _p: False)
    monkeypatch.setattr(before.os.path, "isdir", lambda _p: False)
    assert before._detect_container_or_railway() is False

    monkeypatch.setenv("RAILWAY_ENVIRONMENT", "production")
    assert before._detect_container_or_railway() is True
    monkeypatch.delenv("RAILWAY_ENVIRONMENT", raising=False)

    monkeypatch.setenv("RAILWAY_PROJECT_ID", "proj-123")
    assert before._detect_container_or_railway() is True
    monkeypatch.delenv("RAILWAY_PROJECT_ID", raising=False)

    monkeypatch.setattr(before.os.path, "exists", lambda p: p == "/.dockerenv")
    assert before._detect_container_or_railway() is True
    monkeypatch.setattr(before.os.path, "exists", lambda _p: False)

    monkeypatch.setattr(before.os.path, "isdir", lambda p: p == "/bot")
    assert before._detect_container_or_railway() is True


@pytest.mark.asyncio
async def test_f42_execute_nuke_action_guards_qb_flushes_and_exits_zero(monkeypatch):
    from bot.startup import after
    from bot.utils import os_utils
    from bot.workers.handlers import manage

    monkeypatch.setattr(_bot, "docker_deployed", True)
    monkeypatch.setattr(manage.asyncio, "sleep", AsyncMock())
    monkeypatch.setattr(manage, "edit_message", AsyncMock())
    monkeypatch.setattr(manage, "clean_all_qb", AsyncMock(side_effect=RuntimeError("qb offline")))

    on_term_mock = AsyncMock()
    clean_ws_mock = MagicMock()
    monkeypatch.setattr(after, "on_termination", on_term_mock)
    monkeypatch.setattr(os_utils, "clean_inactive_workspace_dirs", clean_ws_mock)

    replies: list[str] = []

    async def _reply_fn(txt: str):
        replies.append(txt)
        return SimpleNamespace(id=77)

    with pytest.raises(SystemExit) as exc_info:
        await manage._execute_nuke_action(_reply_fn)

    assert exc_info.value.code == 0
    assert any("Trying To Nuke" in r for r in replies)
    on_term_mock.assert_awaited_once_with(exit_process=False)
    clean_ws_mock.assert_called_once()


# ======================================================================
# F47 + F62: tg_gate control pacing & RingThroughputTracker precision
# ======================================================================


def test_f47_tg_gate_configure_and_bot_init_wiring():
    from bot.utils.tg_gate import TelegramGate

    gate = TelegramGate()
    gate.configure(
        min_interval=0.45,
        jitter=0.12,
        burst_limit=3,
        edit_min_interval=9.5,
        progress_min_interval=4.2,
        min_percent_diff=3.5,
    )
    assert gate._baseline_interval == pytest.approx(0.45)
    assert gate._current_interval == pytest.approx(0.45)
    assert gate._jitter == pytest.approx(0.12)
    assert gate._burst_limit == 3
    assert gate._edit_min_interval == pytest.approx(9.5)
    assert gate._progress_min_interval == pytest.approx(4.2)
    assert gate._min_percent_diff == pytest.approx(3.5)

    init_src = Path("bot/__init__.py").read_text(encoding="utf-8")
    assert "tg_gate.configure(" in init_src
    assert "conf.TELEGRAM_CONTROL_MIN_INTERVAL" in init_src
    assert "conf.TELEGRAM_CONTROL_BURST_LIMIT" in init_src


def test_f62_ring_throughput_tracker_preserves_sub_10ms_elapsed():
    from bot.utils.tg_gate import RingThroughputTracker

    tracker = RingThroughputTracker()
    dl_rec = tracker.record_download("fast.mkv", 2 * 1024 * 1024, 0.002)
    ul_rec = tracker.record_upload("fast_out.mkv", 1 * 1024 * 1024, 0.002)

    assert dl_rec["elapsed_s"] == pytest.approx(0.002)
    assert ul_rec["elapsed_s"] == pytest.approx(0.002)
    assert tracker.rolling_dl_mbps() > 0.0
    assert tracker.rolling_ul_mbps() > 0.0


# ======================================================================
# F50 - F53: Queue Stage 3 filtering, cache clear, disk=0, cancel_all
# ======================================================================


def _make_q_entry(name: str, uid: int = 123456789):
    return [name, (uid, MagicMock()), ("", "", ("tg", "None"), None, (False, None))]


@pytest.mark.asyncio
async def test_f50_queue_previews_filter_and_tag_stage3_in_flight(monkeypatch):
    from bot.utils import queue_utils
    from bot.workers.auto import pipeline as pipeline_mod
    from bot.workers.auto import status as status_mod
    from bot.workers.auto import transcode
    from bot.workers.handlers import queue as queue_handler

    q_active = (-1001, 1)
    q_stage3 = (-1001, 2)
    q_pending = (-1001, 3)
    _bot.queue[q_active] = _make_q_entry("active_ep.mkv")
    _bot.queue[q_stage3] = _make_q_entry("uploading_ep.mkv")
    _bot.queue[q_pending] = _make_q_entry("pending_ep.mkv")

    transcode.einfo.queue_id = q_active
    transcode.einfo.current = "active_ep.mkv"
    monkeypatch.setattr(pipeline_mod.upload_pipeline, "_in_flight_qids", {q_stage3})
    monkeypatch.setattr(queue_utils, "tg_gate", SimpleNamespace(
        get_cached_user=AsyncMock(return_value=SimpleNamespace(first_name="User")),
        get_cached_me=AsyncMock(return_value=SimpleNamespace(username="bot")),
    ))
    monkeypatch.setattr(status_mod.tg_gate, "get_cached_me", AsyncMock(return_value=SimpleNamespace(username="bot")))
    monkeypatch.setattr("bot.workers.encoders.encode.get_all_active_encoders", list)

    totals = queue_utils.estimate_queue_totals(_bot.queue)
    assert totals["job_count"] == 2

    q_msg, _ = await queue_utils.get_queue_msg(page=1)
    assert "Uploading (Stage 3):" in q_msg
    assert "<code>1</code> pending" in q_msg
    assert "pending_ep.mkv" in q_msg
    assert "uploading_ep.mkv" not in q_msg

    stat_msg = await status_mod.encodestat()
    assert "Uploading (Stage 3)" in stat_msg
    assert "pending_ep" in stat_msg
    assert "uploading_ep" not in stat_msg

    monkeypatch.setattr(queue_handler, "user_is_allowed", lambda _u: True)
    dry_replies: list[str] = []
    monkeypatch.setattr(
        queue_handler,
        "reply_message",
        AsyncMock(side_effect=lambda _ev, txt, **_kw: dry_replies.append(txt)),
    )
    await queue_handler.queue_dry_run_preview(SimpleNamespace(sender_id=123456789), "", None)
    assert len(dry_replies) == 1
    assert "(Active) active_ep.mkv" in dry_replies[0]
    assert "(Uploading) uploading_ep.mkv" in dry_replies[0]


@pytest.mark.asyncio
async def test_f51_cleanup_download_source_calls_clear_self_cache_unconditionally(monkeypatch):
    from bot.workers.auto import transcode as _tc
    from bot.workers.auto.pipeline import UploadJobContext, UploadPipelineManager
    from bot.workers.downloaders import dl_helpers

    mgr = UploadPipelineManager()
    clear_mock = MagicMock()
    cancel_mock = MagicMock()
    monkeypatch.setattr(dl_helpers, "clear_self_cache", clear_mock)
    monkeypatch.setattr(dl_helpers, "cancel_prefetch", cancel_mock)

    ctx = UploadJobContext(
        queue_id=(-1001, 55),
        chat_id=-1001,
        target_chat_id=-1001,
        target_c_id=-1001,
        enc_id="-1001:55",
        name="ep.mkv",
        fname="ep.mkv",
        out="encode/ep.mkv",
        used_prefetch=False,
        resumed_stage=None,
    )
    await mgr._cleanup_download_source(ctx, _tc)
    clear_mock.assert_called_once_with(target_qid=(-1001, 55))
    cancel_mock.assert_not_called()


@pytest.mark.asyncio
async def test_f52_ensure_disk_headroom_disabled_when_min_free_zero(monkeypatch):
    from bot.workers.auto.pipeline import UploadPipelineManager

    mgr = UploadPipelineManager()
    monkeypatch.setattr(conf, "DISK_MIN_FREE_GB", 0.0)
    probe_fn = MagicMock(side_effect=AssertionError("disk_status_fn should not be called"))

    assert await mgr.ensure_disk_headroom(disk_status_fn=probe_fn) is False
    assert await mgr.ensure_disk_headroom(min_free_gb=0.0, disk_status_fn=probe_fn) is False
    probe_fn.assert_not_called()


@pytest.mark.asyncio
async def test_f53_cancel_all_skips_stale_checkpoints_while_shutdown_preserves(tmp_path, monkeypatch):
    from bot.utils import journal_utils
    from bot.workers.auto.pipeline import (
        PipelineShuttingDownError,
        UploadJobContext,
        UploadPipelineManager,
    )

    out_file = tmp_path / "ep_out.mkv"
    out_file.write_bytes(b"encoded-bytes")

    qid_cancel = (-1001, 71)
    _bot.queue[qid_cancel] = _make_q_entry("ep.mkv")
    started = asyncio.Event()

    async def _slow_proc(_ctx):
        started.set()
        await asyncio.sleep(30.0)

    mgr = UploadPipelineManager()
    mgr._custom_processor = _slow_proc
    ctx = UploadJobContext(
        queue_id=qid_cancel,
        chat_id=-1001,
        target_chat_id=-1001,
        target_c_id=-1001,
        enc_id="-1001:71",
        name="ep.mkv",
        fname="ep.mkv",
        out=str(out_file),
    )
    await mgr.enqueue(ctx)
    await asyncio.wait_for(started.wait(), timeout=2.0)

    await mgr.cancel_all(timeout=1.0)
    assert journal_utils.load_valid_checkpoint(qid_cancel) is None

    # After cancel_all(), _preserve_checkpoints_on_cancel is restored to True for shutdown()
    assert mgr._preserve_checkpoints_on_cancel is True
    qid_shut = (-1001, 72)
    _bot.queue[qid_shut] = _make_q_entry("ep2.mkv")
    started2 = asyncio.Event()

    async def _slow_proc2(_ctx):
        started2.set()
        await asyncio.sleep(30.0)

    mgr._custom_processor = _slow_proc2
    ctx2 = UploadJobContext(
        queue_id=qid_shut,
        chat_id=-1001,
        target_chat_id=-1001,
        target_c_id=-1001,
        enc_id="-1001:72",
        name="ep2.mkv",
        fname="ep2.mkv",
        out=str(out_file),
    )
    await mgr.enqueue(ctx2)
    await asyncio.wait_for(started2.wait(), timeout=2.0)
    await mgr.shutdown(timeout=1.0, preserve_checkpoints=True)
    ckpt = journal_utils.load_valid_checkpoint(qid_shut)
    assert ckpt is not None and ckpt["stage"] == "ENCODED"

    # Enqueue while shutting down also respects _preserve_checkpoints_on_cancel
    with pytest.raises(PipelineShuttingDownError):
        await mgr.enqueue(ctx2)
    mgr.reset()


# ======================================================================
# F61: en_upload folder mode via tg_gate & f_jump preservation
# ======================================================================


@pytest.mark.asyncio
async def test_f61_en_upload_folder_uses_tg_gate_and_preserves_f_jump(tmp_path, monkeypatch):
    from bot.workers.handlers import rebut

    folder = tmp_path / "batch_folder"
    (folder / "sub1").mkdir(parents=True)
    (folder / "sub2").mkdir(parents=True)
    (folder / "sub1" / "01.mkv").write_bytes(b"video-data-1")
    (folder / "sub2" / "02.mkv").write_bytes(b"video-data-2")

    gate_calls: list[object] = []

    async def _fake_gate_execute(fn, *args, **kwargs):
        gate_calls.append(fn)
        return await fn(*args, **kwargs)

    ul_msg = SimpleNamespace(
        id=555,
        chat=SimpleNamespace(id=-1001),
        delete=AsyncMock(),
    )
    chain_reply = AsyncMock(return_value=ul_msg)
    d_msg = SimpleNamespace(id=556, chat=SimpleNamespace(id=-1001), reply=chain_reply)

    class _FakeUploader:
        def __init__(self, _id=None):
            self.force_up_as_files = False
            self.is_cancelled = False
            self.upload_error = None

        async def start(self, *args, **kwargs):
            return d_msg

    ctrl_msg = SimpleNamespace(id=550, chat=SimpleNamespace(id=-1001), delete=AsyncMock())
    ev = SimpleNamespace(
        sender_id=123456789,
        chat_id=-1001,
        id=10,
        is_reply=False,
        reply=AsyncMock(return_value=ctrl_msg),
        reply_to=None,
        reply_to_msg_id=None,
    )

    reply_targets: list[object] = []

    async def _fake_reply_message(target, text, **kwargs):
        reply_targets.append((target, text))
        if "have been uploaded successfully" in text:
            return None  # simulate throttled/None return on summary
        return ctrl_msg

    monkeypatch.setattr(rebut, "user_is_allowed", lambda _u: True)
    monkeypatch.setattr(rebut, "edit_message", AsyncMock())
    monkeypatch.setattr(rebut, "reply_message", _fake_reply_message)
    monkeypatch.setattr(rebut, "uploader", _FakeUploader)
    monkeypatch.setattr(rebut.tg_gate, "execute", _fake_gate_execute)
    monkeypatch.setattr(rebut.asyncio, "sleep", AsyncMock())

    fake_msg = SimpleNamespace(id=10, chat=SimpleNamespace(id=-1001), reply=chain_reply)
    fake_client = SimpleNamespace(get_messages=AsyncMock(return_value=fake_msg))
    await rebut.en_upload(ev, str(folder), fake_client)

    assert chain_reply in gate_calls
    assert ul_msg.delete in gate_calls
    summary_calls = [(tgt, txt) for tgt, txt in reply_targets if "have been uploaded successfully" in txt]
    assert len(summary_calls) == 2
    assert summary_calls[0][0] is ev
    assert summary_calls[1][0] is ev


# ======================================================================
# F63: Scaled critical_gb & closed /window eresume confirm/override
# ======================================================================


@pytest.mark.asyncio
async def test_f63_disk_critical_gb_scales_above_1gb_and_eresume_window_guard(monkeypatch):
    from bot.workers.auto import schedule
    from bot.workers.encoders.encode import Encoder
    from bot.workers.handlers import e_callbacks

    # 1. critical_gb scales to 50% of DISK_MIN_FREE_GB without 1.0 GB cap
    enc = Encoder("f63_disk_enc")
    enc.process = MagicMock(pid=4242, returncode=None)
    enc.pause = MagicMock(return_value=True)
    enc.refresh_progress_card = AsyncMock()
    enc._last_disk_check_mono = 0.0
    monkeypatch.setattr(_bot, "disk_min_free_gb", 10.0, raising=False)
    monkeypatch.setattr(conf, "DISK_MIN_FREE_GB", 10.0)

    seen_min_free: list[float] = []

    def _fake_disk_status(*, path=".", min_free_gb=2.0):
        seen_min_free.append(min_free_gb)
        return {"ok": True, "free_gb": 20.0}

    with patch("bot.utils.os_utils.get_disk_guard_status", side_effect=_fake_disk_status):
        await enc._check_disk_space_once(now_mono=1000.0)
    assert seen_min_free == [pytest.approx(5.0)]

    # 2. Closed /window confirmation & override flow on eresume
    _bot.encode_window = {"start": "02:00", "end": "04:00", "active": False}
    assert schedule.is_encode_window_closed(now=datetime(2026, 1, 1, 12, 0, tzinfo=UTC)) is True

    enc2 = Encoder("f63_win_enc")
    enc2.process = MagicMock(pid=4243, returncode=None)
    enc2._is_paused = True
    enc2.resume = MagicMock(return_value=True)
    enc2.refresh_progress_card = AsyncMock()

    ans_mock = AsyncMock()
    monkeypatch.setattr(e_callbacks, "user_is_owner", lambda _u: True)
    monkeypatch.setattr(e_callbacks, "safe_callback_answer", ans_mock)
    monkeypatch.setattr(e_callbacks, "_resolve_encoder_job", lambda *_a, **_kw: (-1001, 1, enc2))
    monkeypatch.setattr(schedule, "is_encode_window_closed", lambda **_kw: True)

    query = SimpleNamespace(
        id="q1",
        from_user=SimpleNamespace(id=123456789),
        message=SimpleNamespace(chat=SimpleNamespace(id=-1001), id=1),
        data="eresume",
    )

    # First tap warns and blocks
    await e_callbacks.eresume_callback(None, query)
    enc2.resume.assert_not_called()
    assert enc2._window_resume_confirm_until > 0.0
    assert "Encode window is CLOSED" in ans_mock.await_args.args[1]

    # Second tap within 30s resumes and sets _window_override
    await e_callbacks.eresume_callback(None, query)
    enc2.resume.assert_called_once()
    assert enc2._window_override is True

    # Closed window apply_window_state(active=False) skips overridden encoder
    monkeypatch.setattr("bot.workers.encoders.encode.get_all_active_encoders", lambda: [enc2])
    monkeypatch.setattr(schedule, "acquire_pause_lease", lambda _s: "tok")
    monkeypatch.setattr(schedule, "has_active_pause_lease", lambda _s: True)
    enc2._is_paused = False
    enc2.pause = MagicMock(return_value=True)
    schedule.apply_window_state(active=False)
    enc2.pause.assert_not_called()

    # Opening window clears override
    monkeypatch.setattr(schedule, "release_pause_lease_now", lambda _t: None)
    schedule.apply_window_state(active=True)
    assert enc2._window_override is False

    # eresume_force_ bypasses first-tap confirmation immediately
    enc2._is_paused = True
    enc2._window_resume_confirm_until = 0.0
    enc2.resume.reset_mock()
    force_q = SimpleNamespace(
        id="q2",
        from_user=SimpleNamespace(id=123456789),
        message=SimpleNamespace(chat=SimpleNamespace(id=-1001), id=1),
        data="eresume_force_",
    )
    await e_callbacks.eresume_callback(None, force_q)
    enc2.resume.assert_called_once()
    assert enc2._window_override is True


# ======================================================================
# F64: Pass-2 reboot DOWNLOADED dl_path reuse across pass_index mismatch
# ======================================================================


def test_f64_checkpoint_reuses_downloaded_dl_across_pass_mismatch_and_strips_stale(tmp_path):
    from bot.utils import journal_utils

    dl_file = tmp_path / "source.mkv"
    out_file = tmp_path / "pass0_out.mkv"
    dl_file.write_bytes(b"source-video-payload")
    out_file.write_bytes(b"pass0-encoded-payload")

    qid = (-1001, 88)
    journal_utils.record_checkpoint(
        qid,
        "ENCODED",
        pass_index=0,
        dl_path=str(dl_file),
        out_path=str(out_file),
        uploaded_target="telegram",
    )

    # Reboot into Pass 2 (pass_index=1): must downgrade to DOWNLOADED, preserve dl_path, strip stale out_* & uploaded_targets
    ckpt_p1 = journal_utils.load_valid_checkpoint(qid, pass_index=1)
    assert ckpt_p1 is not None
    assert ckpt_p1["stage"] == "DOWNLOADED"
    assert ckpt_p1["pass_index"] == 1
    assert ckpt_p1["dl_path"] == str(dl_file)
    assert "out_path" not in ckpt_p1
    assert "uploaded_targets" not in ckpt_p1

    # Recording DOWNLOADED on pass_index=1 also clears persisted stale out_* & uploaded_targets
    updated = journal_utils.record_checkpoint(qid, "DOWNLOADED", pass_index=1, dl_path=str(dl_file))
    assert "out_path" not in updated
    assert "uploaded_targets" not in updated


# ======================================================================
# F65: normalize_queue_meta_dict() on restore
# ======================================================================


def test_f65_normalize_queue_meta_dict_and_restore_wiring(tmp_path, monkeypatch):
    import pickle

    from bot.startup import before
    from bot.utils import local_db_utils
    from bot.utils.persistence_compat import (
        _normalize_qid_key,
        normalize_queue_meta_dict,
    )

    raw_meta = {
        "-1001 10": {"norm": True, "hardsub": "ar"},
        ("-1002", "20"): {"preset": "fast"},
        (-1003, "30_sub"): {"preset": "slow"},
    }
    norm = normalize_queue_meta_dict(raw_meta)
    assert (-1001, 10) in norm and norm[(-1001, 10)]["norm"] is True
    assert (-1002, 20) in norm and norm[(-1002, 20)]["preset"] == "fast"
    assert (-1003, 30) not in norm and (-1003, "30_sub") in norm
    assert _normalize_qid_key([-1004, "40"]) == (-1004, 40)

    # Verify before.load_db applies normalize_queue_meta_dict
    fake_db = MagicMock()
    fake_db.find_one.return_value = {"queue_meta": pickle.dumps({"-1009 77": {"norm": True}})}
    target_meta: dict = {}
    before.load_db(fake_db, "queue_meta", target_meta, var_type="dict")
    assert (-1009, 77) in target_meta

    # Verify local_db_utils.load_local_db applies normalize_queue_meta_dict
    qmdb_path = Path(local_db_utils.local_qmdb)
    with open(qmdb_path, "wb") as fh:
        pickle.dump({"-1008 42": {"hardsub": "en"}}, fh)
    _bot.queue_meta.clear()
    local_db_utils.load_local_db()
    assert (-1008, 42) in _bot.queue_meta


# ======================================================================
# F66: health_cmd via sync_to_async & cgroup CPU reader
# ======================================================================


@pytest.mark.asyncio
async def test_f66_health_cmd_uses_sync_to_async_and_cgroup_cpu_reader(tmp_path, monkeypatch):
    from bot.utils import telemetry
    from bot.workers.handlers import stuff

    cg_v2 = tmp_path / "cg2"
    cg_v2.mkdir()
    (cg_v2 / "cpu.max").write_text("200000 100000\n", encoding="utf-8")
    (cg_v2 / "cpu.stat").write_text("usage_usec 1000000\n", encoding="utf-8")

    ticks = iter([10.0, 11.0])
    monkeypatch.setattr(telemetry, "time", SimpleNamespace(monotonic=lambda: next(ticks), time=time.time))

    # First sample establishes baseline -> 0.0
    assert telemetry.read_container_cpu_percent(cgroup_v2_dir=str(cg_v2), cgroup_v1_dir=str(tmp_path / "none")) == 0.0

    # Second sample: +500_000 usec over 1.0s across 2.0 vCPUs = 25.0%
    (cg_v2 / "cpu.stat").write_text("usage_usec 1500000\n", encoding="utf-8")
    pct = telemetry.read_container_cpu_percent(cgroup_v2_dir=str(cg_v2), cgroup_v1_dir=str(tmp_path / "none"))
    assert pct == pytest.approx(25.0)

    # health_cmd & health_callback dispatch render_health_card via sync_to_async
    sync_calls: list[object] = []

    async def _fake_sync_to_async(fn, *args, **kwargs):
        sync_calls.append(fn)
        return "<b>Health OK</b>", []

    monkeypatch.setattr(stuff, "user_is_allowed", lambda _u: True)
    monkeypatch.setattr(stuff, "sync_to_async", _fake_sync_to_async)
    monkeypatch.setattr(stuff, "reply_message", AsyncMock())
    monkeypatch.setattr(stuff, "edit_message", AsyncMock())
    monkeypatch.setattr("bot.utils.callback_protocol.safe_callback_answer", AsyncMock())

    ev = SimpleNamespace(sender_id=123456789)
    await stuff.health_cmd(ev, "", None)
    assert len(sync_calls) == 1

    q = SimpleNamespace(
        id="hlth_cb",
        from_user=SimpleNamespace(id=123456789),
        message=SimpleNamespace(chat=SimpleNamespace(id=-1001), id=5),
        data="hlth_refresh",
    )
    await stuff.health_callback(None, q)
    assert len(sync_calls) == 2


# ======================================================================
# F68 + F69 + U8: Logs.txt non-truncation, undo expiry, get_html pool, autorule RLock/cache
# ======================================================================


def test_f68_logs_txt_not_truncated_on_startup():
    init_src = Path("bot/__init__.py").read_text(encoding="utf-8")
    assert "f_d.truncate(0)" not in init_src


def test_f69_expired_undo_snapshot_is_cleared():
    from bot.utils import queue_query

    queue_query.save_queue_undo_snapshot({(-1001, 1): _make_q_entry("a.mkv")}, {}, "test clear", now=100.0)
    assert queue_query.peek_queue_undo_snapshot(max_age_s=60.0, now=120.0) is not None
    assert queue_query.peek_queue_undo_snapshot(max_age_s=60.0, now=200.0) is None
    # Subsequent check even with an earlier timestamp confirms _UNDO_SNAPSHOT was cleared to None
    assert queue_query._UNDO_SNAPSHOT is None


@pytest.mark.asyncio
async def test_f69_get_html_reuses_http_pool_session(aiohttp_server, monkeypatch):
    from bot.utils import bot_utils, http_pool
    from bot.web import intake

    async def _allow_local(url, **_kw):
        return str(url)

    monkeypatch.setattr(intake, "resolve_and_validate_public_http_url", _allow_local)

    async def _page_handler(_req):
        return web.Response(text="<html>ok-pooled</html>")

    app = web.Application()
    app.router.add_get("/page", _page_handler)
    srv = await aiohttp_server(app)

    sess_before = await http_pool.get_http_session()
    body = await bot_utils.get_html(srv.make_url("/page"), timeout=5.0)
    sess_after = await http_pool.get_http_session()

    assert body == "<html>ok-pooled</html>"
    assert sess_after is sess_before


def test_u8_autorule_rlock_and_cached_regex(tmp_path):
    from bot.utils import autorule_utils

    autorule_utils._compile_autorule_regex.cache_clear()
    assert isinstance(autorule_utils._autorules_lock, type(threading.RLock()))

    rule_path = str(tmp_path / "rules.json")
    idx, _ = autorule_utils.add_autorule("re:S\\d+E\\d+ -> preset=anime10", path=rule_path)
    assert idx == 1

    # Re-entrant lock check: holding _autorules_lock while calling delete_autorule must not deadlock
    with autorule_utils._autorules_lock:
        removed = autorule_utils.delete_autorule(1, path=rule_path)
        assert removed["actions"]["preset"] == "anime10"

    p1 = autorule_utils._compile_autorule_regex(r"Frieren.*1080p")
    p2 = autorule_utils._compile_autorule_regex(r"Frieren.*1080p")
    assert p1 is p2
    assert autorule_utils._compile_autorule_regex.cache_info().hits >= 1
