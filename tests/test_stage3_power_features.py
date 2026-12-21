"""Stage 3 tests: OOM retry, Disk Guard + /disk, Queue Total ETA, Quiet Mode, and /failed + retry."""

from __future__ import annotations

import os
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pyrogram.enums import ParseMode
from pyrogram.parser.parser import Parser

from bot.config import _bot, conf
from bot.utils import history_utils, os_utils, queue_utils
from bot.workers.auto import transcode
from bot.workers.encoders.encode import (
    _find_ffmpeg_output_pos,
    build_low_memory_command,
    detect_oom_failure,
)
from bot.workers.handlers import e_callbacks, media_tools
from tests import legacy_events as tele_html


async def _assert_valid_html(text: str, *, expect_expandable: bool = False) -> None:
    parsed_tele, entities_tele = tele_html.parse(text)
    assert parsed_tele
    parser = Parser(None)
    parsed_pyro = await parser.parse(text, ParseMode.HTML)
    assert parsed_pyro and parsed_pyro.get("message")
    if expect_expandable:
        assert any(getattr(ent, "collapsed", False) for ent in entities_tele)
        assert any(getattr(ent, "collapsed", False) for ent in (parsed_pyro.get("entities") or []))


def test_oom_detection_and_low_memory_command_rewriting():
    assert detect_oom_failure(-9, "") is True
    assert detect_oom_failure(137, "") is True
    assert detect_oom_failure(1, "Error while filtering: Out of memory") is True
    assert detect_oom_failure(1, "Invalid data found when processing input") is False

    cmd_list = [
        "ffmpeg", "-y", "-i", "in.mkv",
        "-c:v", "libx265", "-threads", "16", "-rc-lookahead", "40",
        "-x265-params", "aq-mode=3:pools=8:frame-threads=4",
        "out.mkv",
    ]
    out_pos = _find_ffmpeg_output_pos(cmd_list)
    assert cmd_list[out_pos] == "out.mkv"

    rewritten, changed, note = build_low_memory_command(cmd_list)
    assert changed is True
    assert "threads=2" in note
    assert rewritten[-1] == "out.mkv"
    assert rewritten[rewritten.index("-threads") + 1] == "2"
    assert rewritten[rewritten.index("-filter_threads") + 1] == "1"
    assert rewritten[rewritten.index("-filter_complex_threads") + 1] == "1"
    assert rewritten[rewritten.index("-rc-lookahead") + 1] == "8"
    x265_p = rewritten[rewritten.index("-x265-params") + 1]
    assert "aq-mode=3" in x265_p
    assert "pools=1" in x265_p and "frame-threads=1" in x265_p and "rc-lookahead=10" in x265_p

    # Simple x265 command injects -x265-params before output path
    simple = ["ffmpeg", "-i", "in.mp4", "-c:v", "libx265", "out.mp4"]
    rew2, ch2, _ = build_low_memory_command(simple)
    assert ch2 is True
    assert rew2[-1] == "out.mp4"
    assert "-x265-params" in rew2

    # Non-ffmpeg command is left untouched
    non_ff = ["ffprobe", "-v", "error", "in.mp4"]
    rew3, ch3, _ = build_low_memory_command(non_ff)
    assert ch3 is False
    assert rew3 == non_ff


@pytest.mark.asyncio
async def test_execute_encode_with_fallback_oom_retry_once():
    calls = []

    def _make_encoder(*args, **kwargs):
        idx = len(calls)
        enc = MagicMock()
        enc.is_cancelled = False
        enc.process = MagicMock(returncode=-9 if idx == 0 else 0)
        enc.get_stderr_text = MagicMock(return_value="Killed" if idx == 0 else "")
        enc.start = AsyncMock(side_effect=lambda c: calls.append(c))
        enc.callback = AsyncMock(return_value=None)
        enc.await_completion = AsyncMock(return_value=(b"", b""))
        return enc

    cmd = ["ffmpeg", "-i", "src.mkv", "-c:v", "libx265", "dst.mkv"]
    with (
        patch.object(transcode, "encoder", side_effect=_make_encoder),
        patch.object(transcode, "s_remove"),
        patch.object(transcode.tg_gate, "safe_edit_message", AsyncMock(return_value=None)),
    ):
        enc_res, _, _, final_cmd, hw_fb = await transcode.execute_encode_with_fallback(
            cmd=cmd,
            dl="src.mkv",
            out="dst.mkv",
            enc_id="1:1",
            sender=MagicMock(),
            sender_id=100,
            msg_t=MagicMock(),
            op=MagicMock(),
            input_duration=60.0,
            stime=time.time(),
        )

    assert len(calls) == 2
    assert "-threads" in calls[1]
    assert final_cmd == calls[1]
    assert hw_fb is False
    assert getattr(enc_res, "_oom_fallback_used", False) is True
    assert enc_res.process.returncode == 0


def test_disk_guard_and_safe_cleanup(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "downloads").mkdir()
    (tmp_path / "encode").mkdir()
    (tmp_path / "temp").mkdir()
    (tmp_path / "thumbs").mkdir()
    (tmp_path / "temp" / "pytest-tmp").mkdir()

    # Create protected and cleanable temp files
    protected_thumb = tmp_path / "thumb.jpg"
    protected_thumb.write_bytes(b"12345")
    old_temp_thumb = tmp_path / "thumb_123.jpg"
    old_temp_thumb.write_bytes(b"a" * 512)
    stale_temp = tmp_path / "temp" / "stale.bin"
    stale_temp.write_bytes(b"b" * 1024)
    pytest_keep = tmp_path / "temp" / "pytest-tmp" / "keep.bin"
    pytest_keep.write_bytes(b"c" * 256)
    dl_file = tmp_path / "downloads" / "video.mkv"
    dl_file.write_bytes(b"d" * 2048)

    old_mtime = time.time() - 7200
    os.utime(old_temp_thumb, (old_mtime, old_mtime))
    os.utime(stale_temp, (old_mtime, old_mtime))

    stat_low = (100 * 1024**3, 99 * 1024**3, 1 * 1024**3)
    with patch("bot.utils.os_utils.shutil.disk_usage", return_value=stat_low):
        d = os_utils.get_disk_guard_status(min_free_gb=2.0)
    assert d["ok"] is False
    assert d["folders"]["downloads"] == 2048
    assert d["folders"]["temp"] == 1024 + 256

    removed, reclaimed = os_utils.cleanup_safe_temp_files(max_age_s=60.0)
    assert removed == 2
    assert reclaimed == 1024 + 512
    assert protected_thumb.exists()
    assert pytest_keep.exists()
    assert not stale_temp.exists()
    assert not old_temp_thumb.exists()

    rem_ws, rec_ws = os_utils.clean_inactive_workspace_dirs()
    assert rem_ws == 1
    assert rec_ws == 2048
    assert not dl_file.exists()


@pytest.mark.asyncio
async def test_disk_cmd_and_callbacks(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "downloads").mkdir()
    (tmp_path / "encode").mkdir()
    (tmp_path / "temp").mkdir()
    (tmp_path / "temp" / "old.tmp").write_bytes(b"x" * 100)
    (tmp_path / "downloads" / "idle.mkv").write_bytes(b"y" * 200)

    owner_id = int(conf.OWNER.split()[0])
    assert e_callbacks._resolve_callback_handler("dsk_ref") is e_callbacks.disk_tools_callback
    assert e_callbacks._resolve_callback_handler("dsk_tmp") is e_callbacks.disk_tools_callback
    assert e_callbacks._resolve_callback_handler("dsk_dl") is e_callbacks.disk_tools_callback
    assert e_callbacks._resolve_callback_handler("dsk_x") is e_callbacks.disk_tools_callback

    ev = MagicMock(sender_id=owner_id, chat_id=-1001, id=10)
    sent_payload = {}

    async def _cap_reply(_ev, text, **kwargs):
        sent_payload["text"] = text
        sent_payload["buttons"] = kwargs.get("buttons")
        return MagicMock()

    with (
        patch.object(media_tools, "reply_message", side_effect=_cap_reply),
        patch.object(media_tools, "_has_active_encode", return_value=False),
    ):
        await media_tools.disk_cmd(ev, "", None)

    await _assert_valid_html(sent_payload["text"])
    assert "Workspace Disk Monitor" in sent_payload["text"]

    # Clean idle downloads denied when active encode is running
    q_active = SimpleNamespace(from_user=SimpleNamespace(id=owner_id), data=b"dsk_dl", message=MagicMock())
    with (
        patch.object(media_tools, "_has_active_encode", return_value=True),
        patch.object(media_tools, "safe_callback_answer", AsyncMock()) as ans_mock,
    ):
        await media_tools.disk_callback(None, q_active)
        assert "Cannot clean" in ans_mock.await_args.args[1]
        assert (tmp_path / "downloads" / "idle.mkv").exists()

    # Clean idle downloads succeeds when idle for owner
    edited = {}

    async def _cap_edit(_q, text, **kwargs):
        edited["text"] = text
        return MagicMock()

    with (
        patch.object(media_tools, "_has_active_encode", return_value=False),
        patch.object(media_tools, "safe_callback_answer", AsyncMock()),
        patch.object(media_tools, "edit_message", side_effect=_cap_edit),
    ):
        await media_tools.disk_callback(None, q_active)
    assert not (tmp_path / "downloads" / "idle.mkv").exists()
    await _assert_valid_html(edited["text"])


@pytest.mark.asyncio
async def test_queue_total_eta_and_finish_clock(monkeypatch):
    orig_hist = _bot.encode_history
    orig_queue = dict(_bot.queue)
    orig_meta = dict(_bot.queue_meta)
    try:
        _bot.encode_history = {
            "total_jobs": 1,
            "total_input_bytes": 1000,
            "total_output_bytes": 500,
            "total_elapsed_s": 120.0,
            "records": [
                {
                    "timestamp": time.time(),
                    "name": "ep1.mkv",
                    "in_bytes": 1000,
                    "out_bytes": 500,
                    "encode_seconds": 60.0,
                    "media_seconds": 120.0,  # 0.5x RTF
                    "dl_seconds": 10.0,
                    "up_seconds": 10.0,      # 20s overhead
                    "preset": "test",
                }
            ],
        }
        est_s, is_approx = history_utils.estimate_job_seconds(media_seconds=100.0)
        assert is_approx is False
        assert est_s == pytest.approx(70.0, rel=1e-2)  # 100*0.5 + 20

        active_enc = MagicMock()
        active_enc._progress_state.get_processed_seconds = MagicMock(return_value=50.0)
        active_enc._get_active_elapsed_seconds = MagicMock(return_value=25.0)
        active_enc._compute_eta_seconds = MagicMock(return_value=30.0)

        owner_id = int(conf.OWNER.split()[0])
        _bot.queue.clear()
        _bot.queue[(-1001, 1)] = ["ep1.mkv", (owner_id, None), ("v1", "norm", (0, "enc"), None, (True, None))]
        _bot.queue[(-1001, 2)] = ["ep2.mkv", (owner_id, None), ("v1", "norm", (0, "enc"), None, (True, None))]
        _bot.queue_meta = {
            (-1001, 1): {"media_seconds": 100.0},
            (-1001, 2): {"media_seconds": 100.0},
        }
        monkeypatch.setattr("bot.utils.bot_utils.encode_info.queue_id", (-1001, 1))

        tot = queue_utils.estimate_queue_totals(_bot.queue, active_encoder=active_enc)
        assert tot["job_count"] == 2
        assert tot["total_eta_s"] == 100  # 30s active + 70s queued
        assert tot["approx"] is False
        assert tot["finish_clock"]

        with (
            patch("bot.utils.queue_utils.estimate_queue_totals", return_value=tot),
            patch("bot.utils.queue_utils.tg_gate.get_cached_user", AsyncMock(return_value=SimpleNamespace(first_name="Owner"))),
        ):
            q_msg, _ = await queue_utils.get_queue_msg()
        await _assert_valid_html(q_msg)
        assert "Queue ETA:" in q_msg
        assert "All finish ~" in q_msg
    finally:
        _bot.encode_history = orig_hist
        _bot.queue.clear()
        _bot.queue.update(orig_queue)
        _bot.queue_meta = orig_meta


@pytest.mark.asyncio
async def test_quiet_mode_dashboard_digest_and_failed_retry():
    orig_qm = _bot.quiet_mode
    orig_qd = _bot.quiet_dashboard
    orig_qs = _bot.quiet_stats
    orig_failed = list(_bot.failed_jobs)
    orig_queue = dict(_bot.queue)
    try:
        owner_id = int(conf.OWNER.split()[0])
        _bot.quiet_mode = False
        _bot.quiet_dashboard = True
        _bot.quiet_stats = {"ok": 0, "failed": 0, "saved_bytes": 0, "started_at": None, "dashboard_msg": None, "last_dash_edit": 0.0}
        _bot.failed_jobs = []
        _bot.queue.clear()

        replies = []

        async def _cap_reply(_ev, text, **kwargs):
            replies.append((text, kwargs.get("buttons")))
            return MagicMock()

        ev = MagicMock(sender_id=owner_id)
        with patch.object(media_tools, "reply_message", side_effect=_cap_reply):
            await media_tools.quiet_cmd(ev, "on", None)
            assert _bot.quiet_mode is True
            await media_tools.quiet_cmd(ev, "dashboard off", None)
            assert _bot.quiet_dashboard is False
            await media_tools.quiet_cmd(ev, "dashboard on", None)
            assert _bot.quiet_dashboard is True

        await _assert_valid_html(replies[-1][0])

        # Dashboard sends + pins once and respects 60s throttle
        dash_msg = MagicMock()
        dash_msg.pin = AsyncMock()
        dash_msg.unpin = AsyncMock()
        with (
            patch.object(transcode.tg_gate, "execute", AsyncMock(return_value=dash_msg)) as exec_mock,
            patch.object(transcode, "edit_message", AsyncMock(return_value=dash_msg)) as edit_mock,
        ):
            await transcode._update_quiet_dashboard(-1001, active_name="ep1.mkv", stage="Encoding")
            await transcode._update_quiet_dashboard(-1001, active_name="ep1.mkv", stage="Uploading")
            assert exec_mock.await_count == 2  # send_message + pin
            assert edit_mock.await_count == 0  # throttled < 60s

        # Record outcomes + failed job snapshot and emit digest
        transcode._record_quiet_job_outcome(ok=True, saved_bytes=5000)
        transcode._record_quiet_job_outcome(ok=False)
        transcode._record_failed_job(
            (-1001, 99),
            "bad <ep>.mkv",
            "Out of memory",
            job_val=["bad <ep>.mkv", (owner_id, MagicMock()), ("v1", "norm", (0, "enc"), None, (True, None))],
            err_type="OOM",
        )
        assert len(_bot.failed_jobs) == 1

        digest_calls = []

        async def _cap_exec(fn, *args, **kwargs):
            if fn == transcode.tele.send_message:
                digest_calls.append((args, kwargs))
                return SimpleNamespace(id=1001)

        with patch.object(transcode.tg_gate, "execute", side_effect=_cap_exec):
            await transcode._maybe_send_quiet_digest(-1001)
        assert len(digest_calls) == 1
        digest_html = digest_calls[0][0][1]
        await _assert_valid_html(digest_html)
        assert "Quiet Mode Batch Digest" in digest_html
        assert _bot.quiet_stats["ok"] == 0 and _bot.quiet_stats["failed"] == 0

        # Verify /failed callback routing & retry all puts snapshot back into _bot.queue
        assert e_callbacks._resolve_callback_handler("fail_list") is e_callbacks.failed_jobs_callback
        assert e_callbacks._resolve_callback_handler("fail_all") is e_callbacks.failed_jobs_callback
        assert e_callbacks._resolve_callback_handler("fail_clr") is e_callbacks.failed_jobs_callback

        with patch.object(media_tools, "reply_message", side_effect=_cap_reply):
            await media_tools.failed_cmd(ev, "", None)
        await _assert_valid_html(replies[-1][0], expect_expandable=True)

        q_retry = SimpleNamespace(from_user=SimpleNamespace(id=owner_id), data=b"fail_all", message=MagicMock())
        with (
            patch.object(media_tools, "safe_callback_answer", AsyncMock()),
            patch.object(media_tools, "save2db", AsyncMock()) as save_mock,
            patch.object(media_tools, "edit_message", AsyncMock()) as edit_failed,
        ):
            await media_tools.failed_callback(None, q_retry)
        assert (-1001, 99) in _bot.queue
        assert _bot.failed_jobs == []
        assert save_mock.await_count == 1
        await _assert_valid_html(edit_failed.await_args.args[1])
    finally:
        _bot.quiet_mode = orig_qm
        _bot.quiet_dashboard = orig_qd
        _bot.quiet_stats = orig_qs
        _bot.failed_jobs = orig_failed
        _bot.queue.clear()
        _bot.queue.update(orig_queue)


@pytest.mark.asyncio
async def test_stage4_commands_registered_and_icommands_documented():
    from pathlib import Path

    from bot.workers.handlers import stuff

    main_src = Path("bot/__main__.py").read_text(encoding="utf-8")
    for cmd_name in ("disk_cmd", "quiet_cmd", "failed_cmd"):
        assert cmd_name in main_src
    for pat in ('command(["disk"])', 'command(["quiet"])', 'command(["failed"])'):
        assert pat in main_src

    q_txt, _ = stuff.build_icommands_view("queue")
    adm_txt, _ = stuff.build_icommands_view("admin")
    all_txt, _ = stuff.build_icommands_view("all")
    for tab in ("queue", "media", "config", "admin", "all"):
        tab_txt, _ = stuff.build_icommands_view(tab)
        assert len(tab_txt) < 3500
        await _assert_valid_html(tab_txt)
    assert "/failed" in q_txt and "failed" in all_txt
    assert "/disk" in adm_txt and "/quiet" in adm_txt
    assert "disk" in all_txt and "quiet" in all_txt
