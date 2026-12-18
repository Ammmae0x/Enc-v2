"""Regression tests for Stage 1 (Batch A) fixes on top of commit 465fd61."""

from __future__ import annotations

from contextlib import ExitStack
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest

from bot.utils.msg_utils import convert_buttons_to_pyrogram

try:
    from wzgram import types as wz_types
except ImportError:
    from pyrogram import types as wz_types

from bot.config import Config, _bot, conf
from bot.utils import (
    ani_utils,
    bot_utils,
    db_utils,
    local_db_utils,
    msg_utils,
    preset_utils,
    ui_utils,
)
from bot.utils.tg_gate import TelegramMediaGate, _prepare_edit_call_kwargs, tg_gate
from bot.workers.auto import schedule, transcode
from bot.workers.encoders.encode import Encoder, register_encoder, unregister_encoder
from bot.workers.handlers import manage, media_tools, rebut
from bot.workers.handlers import queue as queue_handler


def test_p1_1_telethon_empty_buttons_never_emit_reply_keyboard_markup():
    """Telethon edit_message with empty buttons must pass None, never []."""
    tele_msg = MagicMock()
    tele_msg.edit = AsyncMock()
    del tele_msg.edit_text
    tele_msg.chat_id = -100123

    for empty in ([], (), [[]], [[None]], wz_types.InlineKeyboardMarkup([])):
        _, kw = _prepare_edit_call_kwargs(
            tele_msg,
            "<b>Done</b>",
            empty,
            tele_msg.edit,
            {"parse_mode": "html"},
        )
        assert kw["buttons"] is None
        assert convert_buttons_to_pyrogram(kw["buttons"]) is None


@pytest.mark.asyncio
async def test_p1_2_pre_encode_pause_gate_and_quiet_mode_enpause(tmp_path, monkeypatch):
    """thing() re-checks pause state before launching FFmpeg and never calls enpause() on user media."""
    monkeypatch.setattr(local_db_utils, "local_hdb", str(tmp_path / ".encode_history.pkl"))
    orig_queue = dict(_bot.queue)
    orig_paused = list(_bot.paused)
    orig_qm = _bot.quiet_mode
    try:
        owner_id = int(conf.OWNER.split()[0])
        _bot.quiet_mode = True
        _bot.paused.clear()
        in_file = tmp_path / "src.mkv"
        out_file = tmp_path / "dst.mkv"
        in_file.write_bytes(b"A" * 2048)
        out_file.write_bytes(b"B" * 512)

        user_msg = MagicMock(id=44, media=True, empty=False)
        _bot.queue.clear()
        _bot.queue[(-1001, 44)] = [
            "src.mkv",
            (owner_id, user_msg),
            ("v1", "norm", ("tg", "None"), None, (False, None)),
        ]
        dl_obj = MagicMock(
            path=str(in_file),
            is_cancelled=False,
            download_error=None,
            dl_info=False,
            un_register=MagicMock(),
            clean_download=AsyncMock(),
        )

        async def _dl_then_pause(*_a, **_kw):
            # Simulate /window close during download
            _bot.paused.append("window_pause")
            return str(in_file)

        dl_obj.start = AsyncMock(side_effect=_dl_then_pause)
        events_order = []

        async def _fake_sleep(_s):
            events_order.append("wait_while_paused")
            _bot.paused.clear()

        async def _fake_enc(**_kw):
            events_order.append("encode")
            assert not _bot.paused
            return (MagicMock(process=MagicMock(returncode=0), is_cancelled=False), b"", b"", ["ffmpeg"], False)

        enpause_spy = AsyncMock()
        with ExitStack() as stack:
            for p in (
                patch.object(transcode.asyncio, "sleep", AsyncMock(side_effect=_fake_sleep)),
                patch.object(transcode, "get_disk_guard_status", return_value={"ok": True, "free_gb": 50.0}),
                patch.object(transcode.tg_gate, "get_cached_user", AsyncMock(return_value=SimpleNamespace(first_name="Owner"))),
                patch.object(transcode.tg_gate, "send_status_message", AsyncMock(return_value=None)),
                patch.object(transcode.tg_gate, "execute", AsyncMock(return_value=None)),
                patch.object(transcode, "edit_message", AsyncMock()),
                patch.object(transcode, "downloader", return_value=dl_obj),
                patch.object(transcode, "cache_dl", AsyncMock(return_value=False)),
                patch.object(transcode, "parse", AsyncMock(return_value=("dst.mkv", "Src"))),
                patch.object(transcode, "safe_join_under", side_effect=[str(in_file), str(out_file)]),
                patch.object(transcode, "dynamicthumb", AsyncMock(return_value=("Src", "01", "1", "Sub"))),
                patch.object(transcode, "another", AsyncMock(return_value=("ffmpeg -i {} {}", None, None))),
                patch.object(transcode, "validate_input_file", AsyncMock(return_value=(True, None))),
                patch.object(transcode, "get_file_duration", AsyncMock(return_value=100.0)),
                patch.object(transcode, "execute_encode_with_fallback", AsyncMock(side_effect=_fake_enc)),
                patch.object(transcode, "report_encode_status", AsyncMock()),
                patch.object(transcode, "validate_output_file", AsyncMock(return_value=(True, None))),
                patch.object(transcode, "enpause", enpause_spy),
                patch.object(transcode, "file_exists", side_effect=lambda p: p != transcode.mux_file),
                patch.object(transcode, "custcap", AsyncMock(return_value="cap")),
                patch.object(transcode, "upload_to_all", AsyncMock(return_value=MagicMock(telegram=None, turbo=None))),
                patch.object(transcode, "forward_", AsyncMock()),
                patch.object(transcode, "save2db", AsyncMock()),
            ):
                stack.enter_context(p)
            await transcode.thing()

        assert "wait_while_paused" in events_order
        assert events_order.index("wait_while_paused") < events_order.index("encode")
        assert enpause_spy.await_count == 0
    finally:
        transcode.einfo.reset()
        transcode.ejob.reset(force=True)
        _bot.queue.clear()
        _bot.queue.update(orig_queue)
        _bot.paused[:] = orig_paused
        _bot.quiet_mode = orig_qm


def test_p1_3_window_reopen_never_resumes_disk_or_manual_pause():
    """Resuming/manually pausing or disk-pausing clears stale _paused_by_window."""
    orig_win = _bot.encode_window
    orig_paused = list(_bot.paused)
    enc = Encoder(_id="-1001:888", duration=60.0)
    enc.process = SimpleNamespace(pid=999999, returncode=None)
    enc._signal_process_tree = MagicMock(return_value=True)
    register_encoder("-1001:888", enc)
    try:
        # 1. Window closes -> paused by window
        schedule.apply_window_state(active=False)
        assert enc._is_paused is True
        assert enc._paused_by_window is True

        # 2. Manual resume clears _paused_by_window
        assert enc.resume() is True
        assert enc._is_paused is False
        assert enc._paused_by_window is False

        # 3. Manual / low-disk pause does NOT re-enable _paused_by_window
        assert enc.pause() is True
        enc._paused_by_disk = True
        assert enc._paused_by_window is False

        # Even if _paused_by_window were somehow True, _paused_by_disk blocks window resume
        enc._paused_by_window = True
        res = schedule.apply_window_state(active=True)
        assert res["touched"] == 0
        assert enc._is_paused is True
    finally:
        unregister_encoder("-1001:888")
        schedule._window_pause_token = None
        _bot.encode_window = orig_win
        _bot.paused[:] = orig_paused


def test_p1_4_copy_text_256_char_cap():
    """CopyText buttons exceeding 256 chars are omitted cleanly instead of failing with 400."""
    long_cmd = "ffmpeg -i {} -c:v libx265 " + ("x" * 260) + " {}"
    assert ui_utils.ui_button("📋 Copy", copy_text=long_cmd, style="primary") is None
    assert ui_utils.ui_button("📋 Copy", copy_text="", style="primary") is None
    assert ui_utils.build_copy_buttons("📋 Copy", long_cmd) is None

    ok_cmd = "ffmpeg -i {} -c:v libx265 {}"
    ok_btn = ui_utils.ui_button("📋 Copy", copy_text=ok_cmd, style="primary")
    assert ok_btn is not None

    # Oversized raw InlineKeyboardButton or None placeholders strip cleanly
    oversized_pyro = wz_types.InlineKeyboardButton(
        "📋 Copy",
        copy_text=wz_types.CopyTextButton(text=long_cmd),
    )
    assert msg_utils.convert_buttons_to_pyrogram([[oversized_pyro]]) is None
    assert msg_utils.convert_buttons_to_telethon([[oversized_pyro]]) is None
    assert msg_utils.convert_buttons_to_pyrogram([[None]]) is None


@pytest.mark.asyncio
async def test_p1_5_4096_char_caps_in_clear_rebut_and_media_tools():
    """/clear all, /clear range, /logs chunks, and media_tools error edits stay safely under 4096 chars."""
    orig_queue = dict(_bot.queue)
    try:
        owner_id = int(conf.OWNER.split()[0])
        _bot.queue.clear()
        _bot.queue[(1, 0)] = ["Active_Item.mkv", (owner_id, None), ("v1", "norm", ("tg", "None"), None, (True, None))]
        for idx in range(1, 110):
            _bot.queue[(1, idx)] = [
                f"[ReleaseGroup] Very_Long_Anime_Series_Title_Episode_{idx:03d}_[1080p][HEVC][10bit].mkv",
                (owner_id, None),
                ("v1", "norm", ("tg", "None"), None, (True, None)),
            ]

        sent = []
        ev = MagicMock(sender_id=owner_id, chat_id=owner_id, reply=AsyncMock(side_effect=lambda txt, **_k: sent.append(txt)))
        with (
            patch.object(queue_handler, "reply_message", AsyncMock(side_effect=lambda _e, txt, **_k: sent.append(txt))),
            patch.object(queue_handler, "clean_batch", AsyncMock()),
            patch.object(queue_handler, "save2db", AsyncMock()),
            patch.object(queue_handler, "try_delete", AsyncMock()),
            patch.object(queue_handler.asyncio, "sleep", AsyncMock()),
        ):
            await queue_handler.clearqueue(ev, "all -y", None)

        assert sent and len(sent[-1]) < 4096
        assert "and +" in sent[-1]

        # /clear 1-100 range also capped
        _bot.queue.clear()
        for idx in range(105):
            _bot.queue[(1, idx)] = [
                f"[Group] Long_Range_Title_Episode_{idx:03d}_[1080p][x265].mkv",
                (owner_id, None),
                ("v1", "norm", ("tg", "None"), None, (True, None)),
            ]
        sent.clear()
        with (
            patch.object(queue_handler, "clean_batch", AsyncMock()),
            patch.object(queue_handler, "save2db", AsyncMock()),
            patch.object(queue_handler, "try_delete", AsyncMock()),
            patch.object(queue_handler.asyncio, "sleep", AsyncMock()),
        ):
            await queue_handler.clearqueue(ev, "1-100", None)
        assert sent and len(sent[-1]) < 4096

        # rebut._send_log_chunks wraps single 5000-char line
        log_chunks = []
        with (
            patch.object(rebut, "reply_message", AsyncMock(side_effect=lambda _e, txt, **_k: log_chunks.append(txt) or _e)),
            patch.object(rebut.asyncio, "sleep", AsyncMock()),
        ):
            await rebut._send_log_chunks(ev, "<b>Logs</b>", "X" * 5000)
        assert len(log_chunks) == 2
        assert all(len(c) < 4096 for c in log_chunks)
    finally:
        _bot.queue.clear()
        _bot.queue.update(orig_queue)


@pytest.mark.asyncio
async def test_p2_1_queue_meta_persistence_and_preset_codec_tags(tmp_path, monkeypatch):
    """queue_meta persists across DB reload, survives /failed retry, and parse/custcap honor -pre."""
    monkeypatch.chdir(tmp_path)
    q_file = str(tmp_path / "q.pkl")
    qm_file = str(tmp_path / "qm.pkl")
    monkeypatch.setattr(local_db_utils, "local_qdb", q_file)
    monkeypatch.setattr(local_db_utils, "local_qmdb", qm_file)
    monkeypatch.setattr(db_utils, "database", None)

    orig_q = dict(_bot.queue)
    orig_qm = dict(_bot.queue_meta)
    orig_failed = list(_bot.failed_jobs)
    try:
        _bot.queue.clear()
        _bot.queue_meta.clear()
        _bot.queue[(1, 10)] = ["Show - 01.mkv", (1, None), ("v1", "norm", ("tg", "None"), None, (False, None))]
        _bot.queue_meta[(1, 10)] = {"preset": "svtav1", "media_seconds": 1440.0, "size_bytes": 500_000_000}

        await db_utils.save2db("queue")
        _bot.queue.clear()
        _bot.queue_meta.clear()

        local_db_utils.load_local_db()
        assert _bot.queue_meta[(1, 10)]["preset"] == "svtav1"
        assert _bot.queue_meta[(1, 10)]["media_seconds"] == 1440.0

        # Failed job snapshot preserves queue_meta across /failed retry
        _bot.failed_jobs = []
        transcode._record_failed_job((1, 10), "Show - 01.mkv", "err", job_val=_bot.queue[(1, 10)], err_type="ENCODE")
        transcode.skip((1, 10), force=True)
        assert (1, 10) not in _bot.queue_meta
        with patch.object(media_tools, "save2db", AsyncMock()):
            requeued, _, _ = await media_tools._requeue_failed_jobs()
        assert requeued == 1
        assert _bot.queue_meta[(1, 10)]["preset"] == "svtav1"

        # get_codec / parse / custcap with cmd_override uses preset codec instead of ffmpeg.txt
        svt_cmd = preset_utils.BUILTIN_PRESETS["svtav1"]["command"]
        assert await bot_utils.get_codec(cmd_override=svt_cmd) == "[AV1]"
        with (
            patch.object(ani_utils, "get_cus_tag", AsyncMock(return_value="")),
            patch.object(ani_utils, "get_file_tag", AsyncMock(return_value="1080p")),
        ):
            _, meta_name = await ani_utils.parse(
                "[Sub] Show - 01.mkv", anilist=False, cmd_override=svt_cmd
            )
            assert "[AV1]" in meta_name
            cap = await ani_utils.custcap(
                "[Sub] Show - 01.mkv", "Show.mkv", anilist=False, cmd_override=svt_cmd
            )
            assert "[AV1]" in cap
    finally:
        _bot.queue.clear()
        _bot.queue.update(orig_q)
        _bot.queue_meta.clear()
        _bot.queue_meta.update(orig_qm)
        _bot.failed_jobs = orig_failed


def test_p2_2_window_dst_reconcile_off_sentinel_and_stale_token(tmp_path):
    """reconcile_encode_window self-heals DST drift, respects off sentinel, and re-acquires broken lease."""
    orig_win = _bot.encode_window
    orig_paused = list(_bot.paused)
    orig_env_win = conf.ENCODE_WINDOW
    win_file = str(tmp_path / ".window.txt")
    try:
        tz = ZoneInfo("Africa/Cairo")
        # 2026-04-24 00:30 UTC+2 -> actually 01:30+03:00 after midnight DST jump
        spring_dt = datetime(2026, 4, 24, 1, 30, tzinfo=tz)
        with patch.object(schedule.window_scheduler, "start"):
            # Suppose window was 00:00-01:00 and stuck active=True after skipped 00:00 tick
            schedule.configure_encode_window(
                "00:00-01:00",
                persist=True,
                now=datetime(2026, 4, 24, 0, 10, tzinfo=ZoneInfo("Africa/Cairo")).replace(hour=0, minute=10),
                path=win_file,
            )
        _bot.encode_window["active"] = True
        bot_utils.pause(unpause=True)  # simulates external unpause breaking _window_pause_token
        res = schedule.reconcile_encode_window(now=spring_dt)
        assert res is not None and res["active"] is False
        assert schedule.WINDOW_PAUSE_STATUS in _bot.paused

        # With ENCODE_WINDOW env set, disable_encode_window writes 'off' sentinel
        conf.ENCODE_WINDOW = "01:00-09:00"
        schedule.disable_encode_window(remove_file=True, path=win_file)
        assert (tmp_path / ".window.txt").read_text(encoding="utf-8").strip() == "off"
        schedule.init_encode_window_on_startup(path=win_file)
        assert _bot.encode_window is None
    finally:
        conf.ENCODE_WINDOW = orig_env_win
        _bot.encode_window = orig_win
        _bot.paused[:] = orig_paused
        schedule._window_pause_token = None


@pytest.mark.asyncio
async def test_p2_3_and_p2_4_eviction_cleanup_and_bloat_multipass(tmp_path):
    """_cancelled_keys stays bounded, clean_queue purges metadata, clear 0 works in window pause, bloat keeps pass 2."""
    # 1. P2-3: _cancelled_keys pruned even when _states is small
    pub = tg_gate.progress_publisher
    orig_max = tg_gate._max_cache_size
    try:
        tg_gate._max_cache_size = 5
        pub.reset()
        for i in range(20):
            pub.cancel_job(f"job_{i}")
        async with pub._lock:
            pub._evict_stale_states_locked()
        assert len(pub._cancelled_keys) <= 5
    finally:
        pub.reset()
        tg_gate._max_cache_size = orig_max

    assert not hasattr(msg_utils, "_user_cache")

    # 2. P2-4: /clear 0 works when paused exclusively by window_pause
    orig_queue = dict(_bot.queue)
    orig_meta = dict(_bot.queue_meta)
    orig_maps = dict(_bot.job_map_overrides)
    orig_paused = list(_bot.paused)
    try:
        owner_id = int(conf.OWNER.split()[0])
        _bot.queue.clear()
        _bot.queue[(1, 50)] = ["IdleWindowItem.mkv", (owner_id, None), ("v1", "norm", ("tg", "None"), None, (True, None))]
        _bot.queue_meta[(1, 50)] = {"preset": "anime10"}
        _bot.job_map_overrides[(1, 50)] = ["-map", "0:v"]
        transcode._job_attempts[(1, 50)] = 1
        _bot.paused[:] = [schedule.WINDOW_PAUSE_STATUS]

        ev = MagicMock(sender_id=owner_id, chat_id=owner_id, reply=AsyncMock())
        with (
            patch.object(queue_handler, "clean_batch", AsyncMock()),
            patch.object(queue_handler, "save2db", AsyncMock()),
            patch.object(queue_handler, "try_delete", AsyncMock()),
            patch.object(queue_handler.asyncio, "sleep", AsyncMock()),
        ):
            await queue_handler.clearqueue(ev, "0", None)

        assert (1, 50) not in _bot.queue
        assert (1, 50) not in _bot.job_map_overrides
        assert (1, 50) not in transcode._job_attempts

        # _execute_clean_queue clears all sidecar dicts
        _bot.queue_meta[(2, 1)] = {"preset": "fast720"}
        _bot.job_map_overrides[(2, 1)] = ["-map", "0:v"]
        transcode._job_attempts[(2, 1)] = 1
        with patch.object(manage, "save2db", AsyncMock()):
            await manage._execute_clean_queue()
        assert not _bot.queue_meta and not _bot.job_map_overrides and not transcode._job_attempts
    finally:
        _bot.queue.clear()
        _bot.queue.update(orig_queue)
        _bot.queue_meta.clear()
        _bot.queue_meta.update(orig_meta)
        _bot.job_map_overrides.clear()
        _bot.job_map_overrides.update(orig_maps)
        _bot.paused[:] = orig_paused

    # 3. P2-4: Multi-pass BLOAT_GUARD on pass 1 preserves queue entry for pass 2
    orig_bloat = _bot.bloat_guard
    orig_ratio = _bot.max_output_ratio
    orig_failed = list(_bot.failed_jobs)
    orig_queue2 = dict(_bot.queue)
    try:
        _bot.bloat_guard = True
        _bot.max_output_ratio = 0.98
        _bot.failed_jobs = []
        ff2 = tmp_path / "ffmpeg2.txt"
        ff2.write_text('ffmpeg -i "{}" -vf scale=-2:720 "{}" -y\n', encoding="utf-8")
        in_f = tmp_path / "in.mkv"
        out_f = tmp_path / "out.mkv"
        in_f.write_bytes(b"X" * 1000)
        out_f.write_bytes(b"Y" * 995)

        _bot.paused.clear()
        _bot.queue.clear()
        _bot.queue[(9, 9)] = ["mp.mkv", (123456789, MagicMock(id=9, media=True, empty=False)), ("v1", "norm", ("tg", "None"), None, (False, None))]
        dl_obj = MagicMock(path=str(in_f), is_cancelled=False, download_error=None, dl_info=False, start=AsyncMock(return_value=str(in_f)), un_register=MagicMock(), clean_download=AsyncMock())

        sleep_calls = 0

        async def _bounded_sleep(*_a, **_kw):
            nonlocal sleep_calls
            sleep_calls += 1
            if sleep_calls > 50:
                raise RuntimeError("Infinite sleep spin detected")

        with patch("bot.utils.bot_utils.ffmpeg_file2", str(ff2)):
            transcode.ejob.reset(force=True)
            assert transcode.ejob.jobs() == 2
            with ExitStack() as stack:
                for p in (
                    patch.object(transcode.asyncio, "sleep", side_effect=_bounded_sleep),
                    patch.object(transcode, "get_disk_guard_status", return_value={"ok": True, "free_gb": 50.0}),
                    patch.object(transcode.tg_gate, "get_cached_user", AsyncMock(return_value=SimpleNamespace(first_name="Owner"))),
                    patch.object(transcode.tg_gate, "send_status_message", AsyncMock(return_value=None)),
                    patch.object(transcode.tg_gate, "execute", AsyncMock(return_value=None)),
                    patch.object(transcode, "edit_message", AsyncMock()),
                    patch.object(transcode, "downloader", return_value=dl_obj),
                    patch.object(transcode, "cache_dl", AsyncMock(return_value=False)),
                    patch.object(transcode, "parse", AsyncMock(return_value=("out.mkv", "mp"))),
                    patch.object(transcode, "safe_join_under", side_effect=[str(in_f), str(out_f)]),
                    patch.object(transcode, "dynamicthumb", AsyncMock(return_value=("mp", "01", "1", "Sub"))),
                    patch.object(transcode, "another", AsyncMock(return_value=("ffmpeg -i {} {}", None, None))),
                    patch.object(transcode, "validate_input_file", AsyncMock(return_value=(True, None))),
                    patch.object(transcode, "get_file_duration", AsyncMock(return_value=100.0)),
                    patch.object(transcode, "execute_encode_with_fallback", AsyncMock(return_value=(MagicMock(process=MagicMock(returncode=0), is_cancelled=False), b"", b"", ["ffmpeg"], False))),
                    patch.object(transcode, "report_encode_status", AsyncMock()),
                    patch.object(transcode, "validate_output_file", AsyncMock(return_value=(True, None))),
                    patch.object(transcode, "enpause", AsyncMock()),
                    patch.object(transcode, "file_exists", side_effect=lambda p: p != transcode.mux_file),
                    patch.object(transcode, "save2db", AsyncMock()),
                ):
                    stack.enter_context(p)
                await transcode.thing()

            assert (9, 9) in _bot.queue
            assert transcode.ejob.pending() == str(ff2)
            assert dl_obj.clean_download.await_count == 0
    finally:
        transcode.einfo.reset()
        transcode.ejob.reset(force=True)
        _bot.bloat_guard = orig_bloat
        _bot.max_output_ratio = orig_ratio
        _bot.failed_jobs = orig_failed
        _bot.queue.clear()
        _bot.queue.update(orig_queue2)


def test_p2_5_getfile_min_interval_default_is_safe_floor(monkeypatch):
    """TELEGRAM_GETFILE_MIN_INTERVAL defaults to 0.08s safe base pacing floor."""
    monkeypatch.delenv("TELEGRAM_GETFILE_MIN_INTERVAL", raising=False)
    assert Config().TELEGRAM_GETFILE_MIN_INTERVAL == 0.08
    assert TelegramMediaGate()._getfile_min_interval == 0.08
