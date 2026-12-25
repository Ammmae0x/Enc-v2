"""Tests for Proposal 4: Live FFmpeg Pause/Resume, Size Projection Telemetry, and Queue Promotion."""

import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import psutil
import pytest
from pyrogram.enums import ParseMode
from pyrogram.parser import Parser

from bot.config import _bot
from bot.utils.bot_utils import code, decode
from bot.utils.bot_utils import encode_info as einfo
from bot.utils.callback_protocol import SAFE_CALLBACK_BYTES, register_job_token
from bot.utils.ui_utils import get_button_data_str
from bot.workers.encoders.encode import (
    _MAX_RUNTIME_S,
    Encoder,
    register_encoder,
    unregister_encoder,
)
from bot.workers.handlers import e_callbacks
from bot.workers.handlers import queue as queue_handler


@pytest.mark.asyncio
async def test_encoder_pause_resume_eta_watchdog_and_force_kill():
    """Encoder.pause/resume suspend process tree, exclude paused time from ETA/watchdog, and auto-resume before kill."""
    enc = Encoder(_id="-100555:42", duration=100.0)
    mock_proc = MagicMock(pid=43210, returncode=None)
    mock_proc.terminate = MagicMock()
    mock_proc.kill = MagicMock()
    mock_proc.wait = AsyncMock(return_value=0)
    enc.process = mock_proc
    enc._monotonic_start = 1000.0
    enc._start_time = time.time() - 50.0

    child_proc = MagicMock()
    root_proc = MagicMock()
    root_proc.children.return_value = [child_proc]

    def _btn_data_list(rows):
        out = []
        for row in rows:
            for b in row:
                d_str = get_button_data_str(b)
                assert len(d_str.encode("utf-8")) <= SAFE_CALLBACK_BYTES
                out.append(d_str)
        return out

    assert any(d.startswith("epause") for d in _btn_data_list(enc._event_buttons))
    assert any(d.startswith("epause") for d in _btn_data_list(enc._log_buttons))

    # Pause at monotonic t=1010 (10s active encoding)
    with patch("bot.workers.encoders.encode.psutil.Process", return_value=root_proc), \
         patch("bot.workers.encoders.encode.time.monotonic", return_value=1010.0):
        assert enc.pause() is True
        assert enc.pause() is True  # Idempotent

    root_proc.suspend.assert_called_once()
    child_proc.suspend.assert_called_once()
    assert enc._is_paused is True
    assert any(d.startswith("eresume") for d in _btn_data_list(enc._event_buttons))
    assert any(d.startswith("eresume") for d in _btn_data_list(enc._log_buttons))

    # At monotonic t=1610 (10 min paused): active elapsed stays 10s!
    with patch("bot.workers.encoders.encode.time.monotonic", return_value=1610.0):
        enc._progress_state.out_time_us = 20_000_000  # 20s processed (rate = 20/10 = 2.0s/s -> ETA = 80/2 = 40s)
        assert enc._get_active_elapsed_seconds() == pytest.approx(10.0, abs=0.01)
        event_text, _ = enc._format_progress_messages()
        assert "<b>⏱ Elapsed:</b> <code>00:00:10</code>" in event_text
        assert "<b>⏳ ETA:</b> <code>00:00:40</code>" in event_text
        assert "<i>Paused ⏸</i>" in event_text

    # Resume at monotonic t=1610 -> total paused 600s recorded cleanly
    with patch("bot.workers.encoders.encode.psutil.Process", return_value=root_proc), \
         patch("bot.workers.encoders.encode.time.monotonic", return_value=1610.0):
        assert enc.resume() is True

    child_proc.resume.assert_called_once()
    root_proc.resume.assert_called_once()
    assert enc._is_paused is False
    assert enc._paused_total_s == pytest.approx(600.0, abs=0.01)
    assert any(d.startswith("epause") for d in _btn_data_list(enc._event_buttons))

    # Active elapsed does NOT exceed _MAX_RUNTIME_S just because of paused time
    with patch("bot.workers.encoders.encode.time.monotonic", return_value=1000.0 + _MAX_RUNTIME_S + 500.0):
        assert enc._get_active_elapsed_seconds() == pytest.approx(_MAX_RUNTIME_S - 100.0, abs=0.1)

    # Watchdog skips check while paused and uses active_elapsed when running
    sleep_calls = 0

    async def _watchdog_sleep(_sec):
        nonlocal sleep_calls
        sleep_calls += 1
        if sleep_calls == 1:
            return
        mock_proc.returncode = 0

    with patch("bot.workers.encoders.encode.asyncio.sleep", side_effect=_watchdog_sleep), \
         patch.object(enc, "_force_kill", AsyncMock()) as m_kill, \
         patch("bot.workers.encoders.encode.time.monotonic", return_value=1000.0 + _MAX_RUNTIME_S + 500.0):
        await enc._watchdog()
        assert m_kill.await_count == 0  # 600s paused -> still within _MAX_RUNTIME_S!

    # Critical teardown guard: pausing again and calling _force_kill() MUST resume before terminating!
    mock_proc.returncode = None
    with patch("bot.workers.encoders.encode.psutil.Process", return_value=root_proc), \
         patch("bot.workers.encoders.encode.time.monotonic", return_value=1700.0):
        assert enc.pause() is True

    call_order = []

    orig_resume = enc.resume

    def _rec_resume():
        call_order.append("resume")
        return orig_resume()

    def _rec_term():
        call_order.append("terminate")

    mock_proc.terminate = _rec_term
    with patch("bot.workers.encoders.encode.psutil.Process", return_value=root_proc), \
         patch.object(enc, "resume", side_effect=_rec_resume), \
         patch("bot.workers.encoders.encode.os.getpgid", side_effect=OSError("no killpg"), create=True):
        await enc._force_kill()

    assert call_order == ["resume", "terminate"]

    # Dead/missing PID returns False safely on pause(), while resume() still clears local pause flag
    with patch("bot.workers.encoders.encode.psutil.Process", side_effect=psutil.NoSuchProcess(43210)), \
         patch("bot.workers.encoders.encode.os.getpgid", side_effect=OSError(), create=True):
        assert enc.pause() is False
        enc._is_paused = True
        enc._pause_started_at = 100.0
        assert enc.resume() is True
        assert enc._is_paused is False


@pytest.mark.asyncio
async def test_epause_and_eresume_callbacks_auth_and_toggle():
    """epause/eresume callbacks enforce owner auth and toggle active Encoder + refresh card."""
    job_id = "-100888:77"
    token = register_job_token(job_id)
    enc = Encoder(_id=job_id, duration=60.0)
    enc.process = MagicMock(pid=5555, returncode=None)
    enc.event = MagicMock()
    enc.pause = MagicMock(return_value=True)
    enc.resume = MagicMock(return_value=True)
    enc.refresh_progress_card = AsyncMock()
    code(enc.process, "downloads/a.mkv", "encode/a.mkv", 123456789, 100.0, index=job_id)
    register_encoder(job_id, enc)

    def _q(uid, data):
        q = MagicMock()
        q.from_user = SimpleNamespace(id=uid)
        q.message = SimpleNamespace(chat=SimpleNamespace(id=-100888), id=77)
        q.data = data
        q.id = f"cb_{uid}_{data}"
        q.answer = AsyncMock()
        return q

    try:
        # Non-owner denied cleanly
        q_stranger = _q(999111222, f"epause{token}")
        await e_callbacks.epause_callback(None, q_stranger)
        assert "not allowed" in q_stranger.answer.await_args.args[0].lower()
        assert enc.pause.call_count == 0

        # Owner pauses then resumes cleanly
        q_owner_pause = _q(123456789, f"epause{token}")
        await e_callbacks.epause_callback(None, q_owner_pause)
        enc.pause.assert_called_once()
        enc.refresh_progress_card.assert_awaited_once()
        assert "paused" in q_owner_pause.answer.await_args.args[0].lower()

        q_owner_resume = _q(123456789, f"eresume{token}")
        await e_callbacks.eresume_callback(None, q_owner_resume)
        enc.resume.assert_called_once()
        assert enc.refresh_progress_card.await_count == 2
        assert "resumed" in q_owner_resume.answer.await_args.args[0].lower()
    finally:
        unregister_encoder(job_id)
        decode(job_id, pop=True)


@pytest.mark.asyncio
async def test_encoder_projected_size_and_compression_ratio(tmp_path):
    """Projected size & % saved appear cleanly at >=2% progress, suppress below 2%, and handle 0-byte input."""
    in_file = tmp_path / "source.mkv"
    in_file.write_bytes(b"x" * (100 * 1024 * 1024 // 100))  # 1 MiB
    out_file = tmp_path / "out.mkv"
    out_file.write_bytes(b"y" * 204_800)  # 200 KiB fallback test

    enc = Encoder(_id="-1001:55", duration=100.0)
    enc._out_name = "source_out.mkv"
    enc._dl_name = "source.mkv"
    enc._input_file = str(in_file)
    enc._output_file = str(out_file)
    enc._input_bytes = 1_000_000

    # 1. Suppressed below 2% (< 2.0s out of 100.0s)
    enc._progress_state.update("out_time_us", "1500000")
    enc._progress_state.update("total_size", "50000")
    enc._progress_state.update("progress", "continue")
    text_early, _ = enc._format_progress_messages()
    assert "<b>💾 Size:</b>" not in text_early

    # 2. Active at 25%: current=125KB -> projected=500KB -> 50.0% saved
    enc._progress_state.update("out_time_us", "25000000")
    enc._progress_state.update("total_size", "125000")
    enc._progress_state.update("progress", "continue")
    text_mid, _ = enc._format_progress_messages()
    assert "<b>💾 Size:</b>" in text_mid
    assert "50.0% saved" in text_mid
    assert "~" in text_mid

    # Parses cleanly through Pyrogram HTML parser
    parser = Parser(None)
    parsed = await parser.parse(text_mid, ParseMode.HTML)
    assert parsed is not None and "50.0% saved" in parsed["message"]

    # 3. Fallback to output file size when state.total_size missing, and zero input_bytes safe
    enc._progress_state.total_size = None
    enc._input_bytes = 0
    text_zero_in, _ = enc._format_progress_messages()
    assert "<b>💾 Size:</b>" in text_zero_in
    assert "saved" not in text_zero_in

    # 4. Zero current_bytes omits Size cleanly (no ZeroDivisionError)
    enc._output_file = str(tmp_path / "missing.mkv")
    enc._input_bytes = 1_000_000
    assert "<b>💾 Size:</b>" not in enc._format_progress_messages()[0]


@pytest.mark.asyncio
async def test_promote_queue_reordering_auth_and_prefetch_cancellation():
    """/queue -f and /top reorder queue under queue_lock, protect index 0/active job, and cancel stale prefetch."""
    _bot.queue.clear()
    k0 = (-1001, 10)
    k1 = (-1001, 11)
    k2 = (-1001, 12)
    k3 = (-1001, 13)
    _bot.queue[k0] = ["active.mkv", (123456789, None), (None, None, ("tg", "None"), None, (True, None))]
    _bot.queue[k1] = ["second.mkv", (123456789, None), (None, None, ("tg", "None"), None, (True, None))]
    _bot.queue[k2] = ["third.mkv", (123456789, None), (None, None, ("tg", "None"), None, (True, None))]
    _bot.queue[k3] = ["fourth.mkv", (123456789, None), (None, None, ("tg", "None"), None, (True, None))]
    orig_qid = einfo.queue_id
    einfo.queue_id = k0

    try:
        # 1. Unauthorized user rejected cleanly
        ev_bad = MagicMock(sender_id=999777666, reply=AsyncMock())
        with patch("bot.workers.handlers.queue.try_delete", AsyncMock()) as m_del:
            await queue_handler.promote_queue(ev_bad, "3", None)
            assert m_del.await_count == 1
        assert list(_bot.queue.keys()) == [k0, k1, k2, k3]

        # 2. Index 0 & out-of-bounds rejected safely
        for bad_arg in ("0", "4", "99", "abc"):
            ev_err = MagicMock(sender_id=123456789, reply=AsyncMock())
            await queue_handler.promote_queue(ev_err, bad_arg, None)
            assert list(_bot.queue.keys()) == [k0, k1, k2, k3]

        # 3. /queue -f 3 promotes k3 -> position 1, reconciles prefetch, persists DB
        ev_f = MagicMock(sender_id=123456789, is_channel=False, is_group=False, reply=AsyncMock())
        with patch("bot.workers.handlers.queue.save2db", AsyncMock()) as m_save, \
             patch("bot.workers.downloaders.dl_helpers.reconcile_prefetch_with_queue") as m_rec:
            await queue_handler.listqueue(ev_f, "-f 3", None, deletable=True)
        assert list(_bot.queue.keys()) == [k0, k3, k1, k2]
        m_rec.assert_called_once_with(_bot.queue)
        m_save.assert_awaited_once()
        assert "fourth.mkv" in ev_f.reply.await_args.args[0]

        # 4. /top 2 promotes current index 2 (k1) -> position 1 (right after k0)
        ev_top = MagicMock(sender_id=123456789, reply=AsyncMock())
        with patch("bot.workers.handlers.queue.save2db", AsyncMock()), \
             patch("bot.workers.downloaders.dl_helpers.reconcile_prefetch_with_queue") as m_rec2:
            await queue_handler.promote_queue(ev_top, "2", None)
        assert list(_bot.queue.keys()) == [k0, k1, k3, k2]
        m_rec2.assert_called_once_with(_bot.queue)

        # 5. Bypassed URI at index 0, active job at index 1 -> promoting index 3 places it at index 2 (after active k1)
        #    and stale in-flight prefetch for k3 is cancelled via reconcile_prefetch_with_queue
        from types import SimpleNamespace
        from bot.workers.downloaders import dl_helpers
        einfo.queue_id = k1
        orig_in_flight = dict(dl_helpers.prefetch_manager.in_flight)
        orig_progress = dict(dl_helpers.prefetch_manager.progress_by_qid)
        orig_paused = list(_bot.paused)
        orig_draining = getattr(_bot, "draining", False)
        orig_pac = getattr(_bot, "pause_after_current", False)
        dl_helpers.prefetch_manager.in_flight[k3] = SimpleNamespace(done=lambda: False)
        dl_helpers.prefetch_manager.progress_by_qid[k3] = (10, 100)
        _bot.paused.clear()
        _bot.draining = False
        _bot.pause_after_current = False
        try:
            ev_bypass = MagicMock(sender_id=123456789, reply=AsyncMock())
            with patch("bot.workers.handlers.queue.save2db", AsyncMock()), \
                 patch("bot.utils.telemetry.read_container_memory", return_value={"pct": 25.0}), \
                 patch.object(dl_helpers.prefetch_manager, "has_disk_budget", return_value=True), \
                 patch("bot.workers.downloaders.dl_helpers.cancel_prefetch", return_value=True) as m_cp3:
                await queue_handler.promote_queue(ev_bypass, "3", None)
            assert list(_bot.queue.keys()) == [k0, k1, k2, k3]
            m_cp3.assert_called_once_with(target_qid=k3, preserve_ready=True)
        finally:
            dl_helpers.prefetch_manager.in_flight.clear()
            dl_helpers.prefetch_manager.in_flight.update(orig_in_flight)
            dl_helpers.prefetch_manager.progress_by_qid.clear()
            dl_helpers.prefetch_manager.progress_by_qid.update(orig_progress)
            _bot.paused[:] = orig_paused
            _bot.draining = orig_draining
            _bot.pause_after_current = orig_pac
    finally:
        einfo.queue_id = orig_qid
        _bot.queue.clear()
