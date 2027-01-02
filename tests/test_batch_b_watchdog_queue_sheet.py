"""Lightweight unit tests for Stage 2 (Batch B): Stalled Watchdog, /sortq, /move, /queue -dry, and /sheet."""

from __future__ import annotations

import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from PIL import Image

from bot import pyro
from bot.config import _bot, conf
from bot.utils import sheet_utils
from bot.utils.bot_utils import enc_canceller
from bot.utils.bot_utils import encode_info as einfo
from bot.utils.ui_utils import get_button_data
from bot.workers.auto import transcode
from bot.workers.encoders.encode import Encoder, register_encoder, unregister_encoder
from bot.workers.handlers import e_callbacks, media_tools
from bot.workers.handlers import queue as queue_handler


@pytest.mark.asyncio
async def test_stall_watchdog_detection_snooze_retry_and_skip(tmp_path):
    """Watchdog skips warmup/paused, triggers on flat output/CPU, and handles Wait/Retry/Skip."""
    enc_id = "-1001:900"
    ev_msg = MagicMock(id=900, chat=SimpleNamespace(id=-1001))
    enc = Encoder(_id=enc_id, event=ev_msg, duration=120.0)
    enc._out_name = "ep01.mkv"
    enc.user_id = int(conf.OWNER.split()[0])
    out_file = tmp_path / "out.mkv"
    out_file.write_bytes(b"HEADER")
    enc._output_file = str(out_file)
    enc.process = SimpleNamespace(pid=424242, returncode=None)
    enc._monotonic_start = 1000.0
    enc._stall_warmup_s = 60.0
    enc._sample_process_tree_cpu_seconds = MagicMock(return_value=12.0)

    # 1. During warmup (< 60s elapsed), never triggers
    enc._get_active_elapsed_seconds = MagicMock(return_value=30.0)
    assert enc._check_stall(now_mono=1030.0, stall_timeout_s=300.0) is False

    # 2. Past warmup: baseline -> flat for 300s -> triggers once
    enc._get_active_elapsed_seconds = MagicMock(return_value=100.0)
    assert enc._check_stall(now_mono=1100.0, stall_timeout_s=300.0) is False
    assert enc._check_stall(now_mono=1200.0, stall_timeout_s=300.0) is False  # starts stall clock
    assert enc._check_stall(now_mono=1499.0, stall_timeout_s=300.0) is False
    assert enc._check_stall(now_mono=1500.0, stall_timeout_s=300.0) is True
    assert enc._check_stall(now_mono=1600.0, stall_timeout_s=300.0) is False  # already alerted

    # 3. Output bytes advancing clears stall state
    out_file.write_bytes(b"HEADER" + b"X" * 1024)
    assert enc._check_stall(now_mono=1650.0, stall_timeout_s=300.0) is False
    assert enc._stall_detected_since is None

    # 4. Paused clears stall baseline
    enc._is_paused = True
    assert enc._check_stall(now_mono=1700.0, stall_timeout_s=300.0) is False
    enc._is_paused = False

    # 5. A fresh confirmed stall emits Retry/Skip/Wait buttons.
    assert not enc._check_stall(now_mono=1701.0, stall_timeout_s=300.0)
    assert not enc._check_stall(now_mono=1702.0, stall_timeout_s=300.0)
    assert enc._check_stall(now_mono=2002.0, stall_timeout_s=300.0)
    sent_calls = []
    with patch("bot.utils.msg_utils.reply_message", AsyncMock(side_effect=lambda *a, **kw: sent_calls.append((a, kw)) or MagicMock())):
        await enc._notify_stall()
    assert len(sent_calls) == 1
    btns = sent_calls[0][1]["buttons"]
    cb_list = [get_button_data(b) for row in btns for b in row]
    assert cb_list == [
        f"stl_r_{enc.compact_id}:{enc._stall_alert_nonce}".encode(),
        f"stl_s_{enc.compact_id}:{enc._stall_alert_nonce}".encode(),
        f"stl_w_{enc.compact_id}:{enc._stall_alert_nonce}".encode(),
    ]

    # 6. Actions + e_callbacks routing
    enc._force_kill = AsyncMock()
    register_encoder(enc_id, enc)
    try:
        owner_id = int(conf.OWNER.split()[0])
        q_wait = SimpleNamespace(
            from_user=SimpleNamespace(id=owner_id),
            message=MagicMock(chat=SimpleNamespace(id=-1001), id=901),
            data=f"stl_w_{enc.compact_id}:{enc._stall_alert_nonce}",
            answer=AsyncMock(),
        )
        with patch.object(e_callbacks, "edit_message", AsyncMock()) as mock_edit:
            await e_callbacks.stall_watchdog_callback(pyro, q_wait)
        assert enc._stall_snooze_until > 0
        assert "Snoozed" in mock_edit.await_args.args[1]
        assert mock_edit.await_args.kwargs["buttons"] == []

        msg_retry = await enc.handle_stall_action("retry", canceller=owner_id)
        assert "retrying" in msg_retry.lower()
        assert enc._stall_action == "retry"
        assert enc.is_cancelled is False

        await enc.handle_stall_action("skip", canceller=owner_id)
        assert enc.is_cancelled is True
        enc_canceller().pop(enc_id, None)
    finally:
        unregister_encoder(enc_id)


@pytest.mark.asyncio
async def test_execute_encode_with_fallback_stall_retry():
    """execute_encode_with_fallback re-runs encode when watchdog triggers retry."""
    runs = []

    class _FakeEnc:
        def __init__(self, *a, **kw):
            runs.append(1)
            self._stall_action = "retry" if len(runs) == 1 else None
            self.process = SimpleNamespace(returncode=1 if len(runs) == 1 else 0)
            self.is_cancelled = False
            self._progress_state = MagicMock()

        async def start(self, _cmd):
            pass

        async def callback(self, *_a, **_kw):
            pass

        async def await_completion(self):
            return b"", b""

        def get_stderr_text(self):
            return ""

    with (
        patch.object(transcode, "encoder", side_effect=lambda *a, **kw: _FakeEnc()),
        patch.object(transcode, "s_remove"),
        patch.object(transcode.tg_gate, "safe_edit_message", AsyncMock()),
    ):
        enc, _, _, _, hw_fb = await transcode.execute_encode_with_fallback(
            cmd=["ffmpeg"],
            dl="in.mkv",
            out="out.mkv",
            enc_id="1:1",
            sender=None,
            sender_id=1,
            msg_t=MagicMock(),
            op=None,
            input_duration=10.0,
            stime=0.0,
        )
    assert len(runs) == 2
    assert enc.process.returncode == 0
    assert hw_fb is False


@pytest.mark.asyncio
async def test_sortq_move_and_queue_dry_run():
    """/sortq, /move, and /queue -dry preserve slot 0/active job and format safely under 3500 chars."""
    orig_queue = dict(_bot.queue)
    orig_meta = dict(_bot.queue_meta)
    orig_qid = einfo.queue_id
    try:
        owner_id = int(conf.OWNER.split()[0])
        _bot.queue.clear()
        _bot.queue_meta.clear()
        _bot.queue[(1, 0)] = ["Active_Ep00.mkv", (owner_id, None), ("v1", "norm", ("tg", "None"), None, (False, None))]
        _bot.queue[(1, 1)] = ["Zeta_Ep01.mkv", (owner_id, None), ("v1", "norm", ("tg", "None"), None, (False, None))]
        _bot.queue[(1, 2)] = ["Alpha_Ep02.mkv", (owner_id, None), ("v1", "norm", ("tg", "None"), None, (False, None))]
        _bot.queue[(1, 3)] = ["NoMeta_Ep03.mkv", (owner_id, None), ("v1", "norm", ("tg", "None"), None, (False, None))]
        _bot.queue_meta[(1, 1)] = {"size_bytes": 500_000_000, "media_seconds": 1400.0, "preset": "anime10"}
        _bot.queue_meta[(1, 2)] = {"size_bytes": 150_000_000, "media_seconds": 300.0}
        einfo.queue_id = (1, 0)

        ev = MagicMock(sender_id=owner_id, chat_id=owner_id, is_channel=False, is_group=False, reply=AsyncMock())
        replies = []

        async def _cap(_ev, txt, **kw):
            replies.append(txt)
            return MagicMock()

        with (
            patch.object(queue_handler, "reply_message", AsyncMock(side_effect=_cap)),
            patch.object(queue_handler, "save2db", AsyncMock()),
            patch("bot.workers.downloaders.dl_helpers.reconcile_prefetch_with_queue") as m_reconcile,
        ):
            # 1. /sortq size asc -> Ep02 (150M) first pending, Ep01 (500M), NoMeta last
            await queue_handler.sort_queue(ev, "size asc", None)
            assert list(_bot.queue.keys()) == [(1, 0), (1, 2), (1, 1), (1, 3)]
            assert m_reconcile.call_count == 1
            assert m_reconcile.call_args.args == (_bot.queue,)

            # 2. /move 3 1 -> NoMeta to slot 1
            await queue_handler.move_queue(ev, "3 1", None)
            assert list(_bot.queue.keys()) == [(1, 0), (1, 3), (1, 2), (1, 1)]
            assert m_reconcile.call_count == 2
            assert m_reconcile.call_args.args == (_bot.queue,)

            # 3. Reject moving slot 0
            await queue_handler.move_queue(ev, "0 2", None)
            assert "Cannot move index 0" in replies[-1]
            assert list(_bot.queue.keys()) == [(1, 0), (1, 3), (1, 2), (1, 1)]

            # 4. /queue -dry renders parsed names + preset tag under 3500 chars
            with patch.object(queue_handler, "qparse", AsyncMock(side_effect=lambda name, *_a, **_kw: f"Parsed_{name}")):
                await queue_handler.listqueue(ev, "-dry", None, deletable=False)
            assert len(replies[-1]) < 3500
            assert "Dry-Run Rename Preview" in replies[-1]
            assert "[anime10]" in replies[-1]
    finally:
        einfo.queue_id = orig_qid
        _bot.queue.clear()
        _bot.queue.update(orig_queue)
        _bot.queue_meta.clear()
        _bot.queue_meta.update(orig_meta)


@pytest.mark.asyncio
async def test_sheet_parsing_rendering_and_command(tmp_path):
    """parse_sheet_args, render_contact_sheet (JPEG/PNG), and sheet_cmd work end-to-end without FFmpeg."""
    opts, pos = sheet_utils.parse_sheet_args("6x1 -doc https://example.com/v.mp4")
    assert (opts.rows, opts.cols, opts.as_doc) == (5, 2, True)
    assert pos == ["https://example.com/v.mp4"]

    auto_opts, _ = sheet_utils.parse_sheet_args("-auto on")
    assert auto_opts.auto_action == "on"

    # Build tiny 64x48 synthetic frames (zero FFmpeg)
    frames = []
    for idx in range(6):
        fp = tmp_path / f"f_{idx}.jpg"
        Image.new("RGB", (64, 48), (20 + idx * 30, 80, 140)).save(fp, "JPEG")
        frames.append((float(idx * 15 + 5), str(fp)))

    jpg_out = str(tmp_path / "sheet.jpg")
    png_out = str(tmp_path / "sheet.png")
    sheet_utils.render_contact_sheet(
        frames,
        jpg_out,
        rows=2,
        cols=3,
        filename="Show_S01E01.mkv",
        duration=120.0,
        width=1920,
        height=1080,
        vcodec="hevc",
        acodec="opus",
        bitrate_bps=2_400_000,
        file_size=45_000_000,
        as_png=False,
    )
    sheet_utils.render_contact_sheet(frames, png_out, rows=2, cols=3, filename="Show.mkv", duration=120.0, as_png=True)
    assert os.path.getsize(jpg_out) > 0 and os.path.getsize(png_out) > 0
    with Image.open(jpg_out) as im_j, Image.open(png_out) as im_p:
        assert im_j.format == "JPEG"
        assert im_p.format == "PNG"
        assert im_j.width > 640 and im_j.height > 400

    # Test sheet_cmd -auto toggle + upload flow
    orig_auto_sheet = _bot.auto_sheet
    try:
        owner_id = int(conf.OWNER.split()[0])
        ev = MagicMock(sender_id=owner_id, chat_id=owner_id, id=12)
        replies = []
        with patch.object(media_tools, "reply_message", AsyncMock(side_effect=lambda _e, txt, **_k: replies.append(txt) or MagicMock())):
            await media_tools.sheet_cmd(ev, "-auto on", None)
            assert _bot.auto_sheet is True
            assert "ON" in replies[-1]
            await media_tools.sheet_cmd(ev, "-auto status", None)
            assert "ON" in replies[-1]
            await media_tools.sheet_cmd(ev, "-auto off", None)
            assert _bot.auto_sheet is False

        with (
            patch.object(media_tools, "reply_message", AsyncMock(return_value=MagicMock())),
            patch.object(media_tools, "_acquire_media_source", AsyncMock(return_value=("video.mkv", "Show.mkv", None, None))),
            patch.object(media_tools, "generate_contact_sheet", AsyncMock(return_value=(jpg_out, {"width": 1280, "height": 720, "duration": 90.0, "size_bytes": 1000, "vcodec": "hevc"}))),
            patch.object(sheet_utils.pyro, "send_photo", AsyncMock()) as m_photo,
            patch.object(media_tools, "try_delete", AsyncMock()),
        ):
            await media_tools.sheet_cmd(ev, "2x3", None)
            assert m_photo.await_count == 1
            assert "quote" not in m_photo.await_args.kwargs
    finally:
        _bot.auto_sheet = orig_auto_sheet
