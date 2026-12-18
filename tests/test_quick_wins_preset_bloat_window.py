"""Regression tests for Stage 2 quick-win features: /preset + -pre, bloat guard, /window."""

from __future__ import annotations

from contextlib import ExitStack
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pyrogram.enums import ParseMode
from pyrogram.parser.parser import Parser
from telethon.extensions import html as tele_html

from bot.config import _bot, conf
from bot.utils import msg_utils, preset_utils
from bot.utils.bot_utils import encode_info as einfo
from bot.utils.bot_utils import encode_job as ejob
from bot.utils.bot_utils import get_pause_status
from bot.utils.time_utils import get_display_tz
from bot.workers.auto import schedule, transcode
from bot.workers.encoders.encode import (
    detect_already_encoded_duplicate,
    evaluate_output_bloat,
    register_encoder,
    unregister_encoder,
)
from bot.workers.handlers import e_callbacks, manage, media_tools, stuff
from bot.workers.handlers import queue as queue_handler
from bot.workers.uploaders.coordinator import UploadResult, UploadStageResult


async def _assert_valid_html(text: str) -> None:
    plain, _ = tele_html.parse(text)
    assert plain
    pyro = await Parser(None).parse(text, ParseMode.HTML)
    assert pyro and pyro.get("message")


def test_preset_store_builtins_custom_preservation_and_delete(tmp_path):
    store_path = str(tmp_path / ".presets.json")
    # 1. Built-ins available initially
    loaded = preset_utils.load_presets(path=store_path)
    for name in ("anime10", "fast720", "mobile_h264", "svtav1"):
        assert name in loaded
        assert loaded[name]["builtin"] is True

    # 2. Custom override preserves across reload and never gets overwritten by built-ins
    custom_cmd = 'ffmpeg -i "{}" -c:v libx265 -preset slow -crf 18 "{}" -y'
    saved = preset_utils.save_preset("anime10", custom_cmd, path=store_path)
    assert saved["custom"] is True
    assert "crf=18" in saved["summary"]

    reloaded = preset_utils.load_presets(path=store_path)
    assert reloaded["anime10"]["command"] == custom_cmd
    assert reloaded["anime10"]["custom"] is True
    assert "svtav1" in reloaded

    # 3. Deleting a built-in keeps it deleted across reloads; saving custom preset works
    assert preset_utils.delete_preset("svtav1", path=store_path) is True
    assert "svtav1" not in preset_utils.load_presets(path=store_path)
    preset_utils.save_preset("my_hevc", 'ffmpeg -i "{}" -c:v libx265 -crf 24 "{}"', path=store_path)
    assert "my_hevc" in preset_utils.load_presets(path=store_path)

    # Invalid preset names are rejected
    with pytest.raises(ValueError):
        preset_utils.normalize_preset_name("bad preset!")


@pytest.mark.asyncio
async def test_preset_cmd_and_callbacks_and_per_job_flag(tmp_path, monkeypatch):
    store_path = str(tmp_path / ".presets.json")
    ff_path = str(tmp_path / "ffmpeg.txt")
    Path(ff_path).write_text("ffmpeg -i {} -c:v libx265 {}\n", encoding="utf-8")

    monkeypatch.setattr(preset_utils, "PRESETS_FILE", store_path)
    monkeypatch.setattr(preset_utils, "ffmpeg_file", ff_path)

    owner_id = int(conf.OWNER.split()[0])
    replies = []

    async def _cap_reply(_ev, text, **kwargs):
        replies.append((text, kwargs.get("buttons")))
        return MagicMock()

    ev = SimpleNamespace(sender_id=owner_id, is_reply=False)
    with (
        patch.object(manage, "reply_message", side_effect=_cap_reply),
        patch("bot.utils.db_utils.save2db2", AsyncMock()) as db_save,
    ):
        await manage.preset_cmd(ev, "", None)
        await _assert_valid_html(replies[-1][0])

        await manage.preset_cmd(ev, 'save Night_x265 ffmpeg -i "{}" -c:v libx265 -crf 21 "{}" -y', None)
        await _assert_valid_html(replies[-1][0])
        assert preset_utils.get_preset("night_x265", path=store_path) is not None

        await manage.preset_cmd(ev, "load night_x265", None)
        assert "crf 21" in Path(ff_path).read_text(encoding="utf-8") or "-crf 21" in Path(ff_path).read_text(encoding="utf-8")
        assert db_save.await_count == 1

    # Interactive pre_* callbacks: pre_ins_, pre_use_, pre_del_, pre_x
    edits = []

    async def _cap_edit(_q, text, **kwargs):
        edits.append((text, kwargs.get("buttons")))
        return _q

    inner_msg = SimpleNamespace(delete=AsyncMock())
    assert e_callbacks._resolve_callback_handler("pre_ref") is e_callbacks.preset_tools_callback

    with (
        patch.object(manage, "safe_callback_answer", AsyncMock()),
        patch.object(manage, "edit_message", side_effect=_cap_edit),
        patch("bot.utils.db_utils.save2db2", AsyncMock()),
    ):
        q_ins = SimpleNamespace(from_user=SimpleNamespace(id=owner_id), data=b"pre_ins_fast720", message=inner_msg)
        await manage.preset_callback(None, q_ins)
        await _assert_valid_html(edits[-1][0])
        btns = msg_utils.convert_buttons_to_pyrogram(edits[-1][1])
        assert any(btn.copy_text for row in btns.inline_keyboard for btn in row)

        q_use = SimpleNamespace(from_user=SimpleNamespace(id=owner_id), data=b"pre_use_fast720", message=inner_msg)
        await manage.preset_callback(None, q_use)
        assert "libx264" in Path(ff_path).read_text(encoding="utf-8")

        q_del = SimpleNamespace(from_user=SimpleNamespace(id=owner_id), data=b"pre_del_night_x265", message=inner_msg)
        await manage.preset_callback(None, q_del)
        assert preset_utils.get_preset("night_x265", path=store_path) is None

        q_close = SimpleNamespace(from_user=SimpleNamespace(id=owner_id), data=b"pre_x", message=inner_msg)
        await manage.preset_callback(None, q_close)
        assert inner_msg.delete.await_count == 1

    # Per-job -pre flag in pencode + enleech + unknown preset rejection
    orig_queue = dict(_bot.queue)
    orig_meta = dict(_bot.queue_meta)
    orig_sas = _bot.sas
    try:
        _bot.queue.clear()
        _bot.queue_meta.clear()
        _bot.sas = True

        # pencode with valid -pre anime10 stores queue_meta[qid]["preset"]
        media_msg = SimpleNamespace(
            id=801,
            chat=SimpleNamespace(id=owner_id),
            from_user=SimpleNamespace(id=owner_id),
            document=SimpleNamespace(mime_type="video/x-matroska", file_size=5000, duration=60),
            video=None,
            caption="Show_01.mkv",
        )
        with (
            patch.object(queue_handler, "save2db", AsyncMock()),
            patch.object(queue_handler.tg_gate, "send_status_message", AsyncMock(return_value=None)),
            patch.object(queue_handler.tg_gate, "execute", AsyncMock(return_value=None)),
        ):
            ok = await queue_handler.pencode(media_msg, "-pre anime10", sender_id=owner_id)
        assert ok is True
        assert _bot.queue_meta[(owner_id, 801)]["preset"] == "anime10"
        pre_name, pre_cmd = preset_utils.resolve_job_preset_command((owner_id, 801), path=store_path)
        assert pre_name == "anime10" and "libx265" in pre_cmd

        # Unknown preset rejected cleanly before queueing
        bad_msg = SimpleNamespace(
            id=802,
            chat=SimpleNamespace(id=owner_id),
            from_user=SimpleNamespace(id=owner_id),
            document=SimpleNamespace(mime_type="video/x-matroska", file_size=5000, duration=60),
            video=None,
            caption="Show_02.mkv",
        )
        with (
            patch.object(queue_handler, "reply_message", AsyncMock()) as rep_err,
            patch.object(queue_handler.tg_gate, "send_status_message", AsyncMock(return_value=None)),
        ):
            ok_bad = await queue_handler.pencode(bad_msg, "-pre nonexistent_p", sender_id=owner_id)
        assert ok_bad is False
        assert (owner_id, 802) not in _bot.queue
        assert "Unknown preset" in rep_err.await_args.args[1]

        # enleech rejects unknown preset cleanly
        ev_leech = SimpleNamespace(chat_id=-1001, sender_id=owner_id, is_reply=False, reply_to=None, reply=AsyncMock())
        await queue_handler.enleech(ev_leech, "-pre missing_pre https://example.com/v.mp4", None)
        assert "Unknown preset" in ev_leech.reply.await_args.args[0]
    finally:
        _bot.queue.clear()
        _bot.queue.update(orig_queue)
        _bot.queue_meta.clear()
        _bot.queue_meta.update(orig_meta)
        _bot.sas = orig_sas


def test_duplicate_detection_and_output_bloat_helpers():
    hist = {
        "records": [
            {"name": "Ep01_[1080p].mkv", "input_bytes": 100_000, "output_bytes": 35_000, "saved_pct": 65.0},
        ]
    }
    dup_out = detect_already_encoded_duplicate("Reupload.mkv", 35_000, hist)
    assert dup_out and dup_out["match_kind"] == "already_encoded_output"

    dup_src = detect_already_encoded_duplicate("Ep01_[1080p].mkv", 100_000, hist)
    assert dup_src and dup_src["match_kind"] == "identical_source"

    assert detect_already_encoded_duplicate("Other.mkv", 99_999, hist) is None

    bloated, ratio = evaluate_output_bloat(1000, 990, 0.98)
    assert bloated is True and ratio == pytest.approx(0.99)
    bloated_ok, ratio_ok = evaluate_output_bloat(1000, 600, 0.98)
    assert bloated_ok is False and ratio_ok == pytest.approx(0.6)


@pytest.mark.asyncio
async def test_parse_bloat_guard_and_pipeline_abort(tmp_path):
    orig_queue = dict(_bot.queue)
    orig_failed = list(_bot.failed_jobs)
    orig_bloat = _bot.bloat_guard
    orig_ratio = _bot.max_output_ratio
    orig_hist = _bot.encode_history
    orig_qm = _bot.quiet_mode
    try:
        owner_id = int(conf.OWNER.split()[0])
        ev = SimpleNamespace(sender_id=owner_id, reply=AsyncMock())
        with patch.object(manage, "msg_sleep_delete", AsyncMock()):
            await manage.discap(ev, "bloat_guard on", None)
            assert _bot.bloat_guard is True
            await manage.discap(ev, "bloat_guard", None)
            assert "ON" in ev.reply.await_args.args[0]
            await manage.discap(ev, "bloat_guard off", None)
            assert _bot.bloat_guard is False

        # Enable bloat guard & verify thing() aborts upload when output >= input * 0.98
        _bot.bloat_guard = True
        _bot.max_output_ratio = 0.98
        _bot.quiet_mode = False
        _bot.failed_jobs = []
        _bot.encode_history = {"total_jobs": 0, "total_input_bytes": 0, "total_output_bytes": 0, "total_elapsed_s": 0.0, "records": []}

        in_file = tmp_path / "src.mkv"
        out_file = tmp_path / "dst.mkv"
        in_file.write_bytes(b"A" * 1000)
        out_file.write_bytes(b"B" * 995)  # 0.995x >= 0.98 -> bloated!

        _bot.queue.clear()
        _bot.queue[(-1001, 44)] = [
            "src.mkv",
            (owner_id, MagicMock(id=44, media=True, empty=False)),
            ("v1", "norm", ("tg", "None"), None, (False, None)),
        ]
        dl_obj = MagicMock(
            path=str(in_file), is_cancelled=False, download_error=None, dl_info=False,
            start=AsyncMock(return_value=str(in_file)), un_register=MagicMock(), clean_download=AsyncMock(),
        )
        up_spy = AsyncMock(return_value=UploadStageResult(telegram=UploadResult(destination="telegram", success=True, state="SUCCESS")))

        with ExitStack() as stack:
            for p in (
                patch.object(transcode.asyncio, "sleep", AsyncMock()),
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
                patch.object(transcode, "execute_encode_with_fallback", AsyncMock(return_value=(MagicMock(process=MagicMock(returncode=0), is_cancelled=False), b"", b"", ["ffmpeg"], False))),
                patch.object(transcode, "report_encode_status", AsyncMock()),
                patch.object(transcode, "validate_output_file", AsyncMock(return_value=(True, None))),
                patch.object(transcode, "enpause", AsyncMock()),
                patch.object(transcode, "file_exists", side_effect=lambda p: p != transcode.mux_file),
                patch.object(transcode, "upload_to_all", up_spy),
                patch.object(transcode, "save2db", AsyncMock()),
            ):
                stack.enter_context(p)
            await transcode.thing()

        assert up_spy.await_count == 0
        assert not out_file.exists()
        assert len(_bot.failed_jobs) == 1
        assert _bot.failed_jobs[0]["err_type"] == "BLOAT_GUARD"
    finally:
        einfo.reset()
        ejob.reset(force=True)
        _bot.queue.clear()
        _bot.queue.update(orig_queue)
        _bot.failed_jobs = orig_failed
        _bot.bloat_guard = orig_bloat
        _bot.max_output_ratio = orig_ratio
        _bot.encode_history = orig_hist
        _bot.quiet_mode = orig_qm


@pytest.mark.asyncio
async def test_window_cairo_scheduler_and_command(tmp_path, monkeypatch):
    win_file = str(tmp_path / ".window.txt")
    orig_win = _bot.encode_window
    orig_paused = list(_bot.paused)
    try:
        # Pure time checks (same-day & overnight in Africa/Cairo)
        tz = get_display_tz()
        assert schedule.parse_window_spec("01:00-09:00") == ((1, 0), (9, 0))
        assert schedule.parse_window_spec("23:00-07:00") == ((23, 0), (7, 0))
        with pytest.raises(ValueError):
            schedule.parse_window_spec("09:00-09:00")
        with pytest.raises(ValueError):
            schedule.parse_window_spec("25:00-07:00")

        assert schedule.is_within_window(datetime(2026, 11, 17, 2, 30, tzinfo=tz), (1, 0), (9, 0)) is True
        assert schedule.is_within_window(datetime(2026, 11, 17, 14, 0, tzinfo=tz), (1, 0), (9, 0)) is False
        assert schedule.is_within_window(datetime(2026, 11, 17, 23, 30, tzinfo=tz), (23, 0), (7, 0)) is True
        assert schedule.is_within_window(datetime(2026, 11, 17, 3, 15, tzinfo=tz), (23, 0), (7, 0)) is True
        assert schedule.is_within_window(datetime(2026, 11, 17, 12, 0, tzinfo=tz), (23, 0), (7, 0)) is False

        # Mock active & manually paused encoders to verify selective pause/resume
        enc_running = MagicMock(_is_paused=False)
        enc_running.pause = MagicMock(side_effect=lambda: setattr(enc_running, "_is_paused", True) or True)
        enc_running.resume = MagicMock(side_effect=lambda: setattr(enc_running, "_is_paused", False) or True)
        enc_running.refresh_progress_card = AsyncMock()

        enc_manual = MagicMock(_is_paused=True, _paused_by_window=False)
        enc_manual.pause = MagicMock(return_value=False)
        enc_manual.resume = MagicMock(return_value=True)

        register_encoder("wtest1", enc_running)
        register_encoder("wtest2", enc_manual)
        try:
            with patch.object(schedule.window_scheduler, "start"):
                # Configure outside active hours -> acquires window_pause lease & pauses enc_running only
                closed_now = datetime(2026, 11, 17, 15, 0, tzinfo=tz)
                st = schedule.configure_encode_window("23:00-07:00", now=closed_now, path=win_file)
                assert st["active"] is False
                assert schedule.WINDOW_PAUSE_STATUS in _bot.paused
                assert get_pause_status() == schedule.WINDOW_PAUSE_STATUS
                assert Path(win_file).read_text(encoding="utf-8").strip() == "23:00-07:00"
                assert enc_running.pause.call_count == 1
                assert enc_running._paused_by_window is True
                assert enc_manual.pause.call_count == 0

                # Window opens -> releases lease & resumes ONLY enc_running
                await schedule._on_window_open()
                assert schedule.WINDOW_PAUSE_STATUS not in _bot.paused
                assert enc_running.resume.call_count == 1
                assert enc_running._paused_by_window is False
                assert enc_manual.resume.call_count == 0
        finally:
            unregister_encoder("wtest1")
            unregister_encoder("wtest2")

        # Command handler /window + /window off
        owner_id = int(conf.OWNER.split()[0])
        replies = []

        async def _cap_reply(_ev, text, **kwargs):
            replies.append(text)
            return MagicMock()

        monkeypatch.setattr(schedule, "WINDOW_FILE", win_file)
        ev = SimpleNamespace(sender_id=owner_id)
        with (
            patch.object(media_tools, "reply_message", side_effect=_cap_reply),
            patch.object(schedule.window_scheduler, "start"),
        ):
            await media_tools.window_cmd(ev, "01:00-09:00", None)
            await _assert_valid_html(replies[-1])
            await media_tools.window_cmd(ev, "status", None)
            await _assert_valid_html(replies[-1])
            await media_tools.window_cmd(ev, "off", None)
            await _assert_valid_html(replies[-1])
            assert _bot.encode_window is None
            assert not Path(win_file).exists()
    finally:
        schedule.disable_encode_window(remove_file=False, path=win_file)
        _bot.encode_window = orig_win
        _bot.paused[:] = orig_paused


@pytest.mark.asyncio
async def test_quick_wins_registered_and_documented():
    main_src = Path("bot/__main__.py").read_text(encoding="utf-8")
    assert 'command(["preset"])' in main_src and "preset_cmd" in main_src
    assert 'command(["window"])' in main_src and "window_cmd" in main_src

    for tab in ("queue", "media", "config", "admin", "all"):
        txt, _ = stuff.build_icommands_view(tab)
        assert len(txt) < 3500
        await _assert_valid_html(txt)

    cfg_txt, _ = stuff.build_icommands_view("config")
    adm_txt, _ = stuff.build_icommands_view("admin")
    all_txt, _ = stuff.build_icommands_view("all")
    assert "/preset" in cfg_txt and "preset" in all_txt
    assert "/window" in adm_txt and "window" in all_txt

    env_txt = Path(".env.sample").read_text(encoding="utf-8")
    readme_txt = Path("README.md").read_text(encoding="utf-8")
    for key in ("BLOAT_GUARD", "MAX_OUTPUT_RATIO", "ENCODE_WINDOW"):
        assert key in env_txt
        assert key in readme_txt
    assert "/preset" in readme_txt and "/window" in readme_txt
