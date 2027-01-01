"""Stage 1 stabilization regression tests covering P1.1–P1.5 and P2.1–P2.3."""

from __future__ import annotations

import asyncio
import time
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pyrogram.enums import ParseMode
from pyrogram.parser.parser import Parser

from bot.config import _bot, conf
from bot.startup.before import EnTimer
from bot.utils import msg_utils
from bot.utils.bot_utils import encode_info as einfo
from bot.utils.bot_utils import encode_job as ejob
from bot.workers.auto import transcode
from bot.workers.downloaders.download import Downloader
from bot.workers.encoders.encode import Encoder
from bot.workers.handlers import manage, media_tools
from bot.workers.uploaders.coordinator import UploadResult, UploadStageResult
from tests import legacy_events as tele_html


def _strict_tele_op():
    """Telethon-like message mock whose .reply() rejects Pyrogram-only args/enums."""
    sent_calls = []

    async def _reply(text, **kwargs):
        if "disable_web_page_preview" in kwargs:
            raise TypeError("send_message() got an unexpected keyword argument 'disable_web_page_preview'")
        pm = kwargs.get("parse_mode")
        if pm is not None and not isinstance(pm, str):
            raise TypeError(f"Invalid parse mode type {type(pm)}")
        if pm == "html":
            parsed, _ = tele_html.parse(text)
            assert parsed
        sent_calls.append((text, kwargs))
        return MagicMock(id=999)

    op = MagicMock()
    op.id = 555
    op.chat_id = -100999
    op.reply = AsyncMock(side_effect=_reply)
    op.edit = AsyncMock(return_value=op)
    op.delete = AsyncMock()
    return op, sent_calls


@pytest.mark.asyncio
async def test_p1_1_op_reply_stats_in_quiet_and_remote_only(tmp_path):
    orig_queue = dict(_bot.queue)
    orig_qm = _bot.quiet_mode
    orig_qd = _bot.quiet_dashboard
    orig_qs = _bot.quiet_stats
    orig_log_ch = conf.LOG_CHANNEL
    try:
        owner_id = int(conf.OWNER.split()[0])
        in_file = tmp_path / "Show_S01E01.mkv"
        out_file = tmp_path / "Show_S01E01_enc.mkv"
        in_file.write_bytes(b"0" * 4096)
        out_file.write_bytes(b"1" * 2048)

        for mode in ("quiet", "remote_only"):
            in_file.write_bytes(b"0" * 4096)
            out_file.write_bytes(b"1" * 2048)
            op, op_calls = _strict_tele_op()
            _bot.queue.clear()
            _bot.queue[(-1001, 10)] = [
                "Show_S01E01.mkv",
                (owner_id, MagicMock(id=10, media=True, empty=False)),
                ("v1", "norm", ("tg", "None"), None, (False, None)),
            ]
            _bot.quiet_mode = mode == "quiet"
            _bot.quiet_dashboard = False
            _bot.quiet_stats = {
                "ok": 0,
                "failed": 0,
                "saved_bytes": 0,
                "started_at": None,
                "dashboard_msg": None,
                "last_dash_edit": 0.0,
            }
            conf.LOG_CHANNEL = -100999

            dl_obj = MagicMock()
            dl_obj.path = str(in_file)
            dl_obj.is_cancelled = False
            dl_obj.download_error = None
            dl_obj.dl_info = False
            dl_obj.start = AsyncMock(return_value=str(in_file))
            dl_obj.un_register = MagicMock()
            dl_obj.clean_download = AsyncMock()

            up_stage = UploadStageResult(
                telegram=(
                    UploadResult(destination="telegram", success=True, state="SUCCESS", message=MagicMock(id=777, copy=AsyncMock()))
                    if mode == "quiet"
                    else None
                ),
                turbo=(
                    UploadResult(destination="turbo", success=True, state="SUCCESS", video_id="vid123")
                    if mode == "remote_only"
                    else None
                ),
            )

            async def _exec(fn, *args, **kwargs):
                if fn == transcode.tele.send_message:
                    return op
                if fn == op.reply or fn == op.reply:
                    return await op.reply(*args, **kwargs)
                return None

            with ExitStack() as stack:
                for p in (
                    patch.object(transcode.asyncio, "sleep", AsyncMock()),
                    patch.object(transcode, "get_disk_guard_status", return_value={"ok": True, "free_gb": 50.0}),
                    patch.object(transcode.tg_gate, "get_cached_user", AsyncMock(return_value=SimpleNamespace(first_name="Owner"))),
                    patch.object(transcode.tg_gate, "send_status_message", AsyncMock(return_value=None)),
                    patch.object(transcode.tg_gate, "execute", side_effect=_exec),
                    patch.object(transcode, "downloader", return_value=dl_obj),
                    patch.object(transcode, "cache_dl", AsyncMock(return_value=False)),
                    patch.object(transcode, "parse", AsyncMock(return_value=("Show_S01E01_enc.mkv", "Show"))),
                    patch.object(transcode, "safe_join_under", side_effect=[str(in_file), str(out_file)]),
                    patch.object(transcode, "dynamicthumb", AsyncMock(return_value=("Show", "01", "1", "Sub"))),
                    patch.object(transcode, "another", AsyncMock(return_value=("ffmpeg -i {} {}", None, None))),
                    patch.object(transcode, "validate_input_file", AsyncMock(return_value=(True, None))),
                    patch.object(transcode, "get_file_duration", AsyncMock(return_value=120.0)),
                    patch.object(
                        transcode,
                        "execute_encode_with_fallback",
                        AsyncMock(return_value=(MagicMock(process=MagicMock(returncode=0), is_cancelled=False), b"", b"", ["ffmpeg"], False)),
                    ),
                    patch.object(transcode, "report_encode_status", AsyncMock()),
                    patch.object(transcode, "validate_output_file", AsyncMock(return_value=(True, None))),
                    patch.object(transcode, "enpause", AsyncMock()),
                    patch.object(transcode, "file_exists", side_effect=lambda p: p != transcode.mux_file),
                    patch.object(transcode, "custcap", AsyncMock(return_value="cap")),
                    patch.object(transcode, "upload_to_all", AsyncMock(return_value=up_stage)),
                    patch.object(transcode, "info", AsyncMock(return_value=None)),
                    patch.object(transcode, "record_encode_history", AsyncMock()),
                    patch.object(transcode, "forward_", AsyncMock()),
                    patch.object(transcode, "save2db", AsyncMock()),
                ):
                    stack.enter_context(p)
                await transcode.thing()

            assert any("Encode Complete" in txt and kw.get("parse_mode") == "html" and kw.get("link_preview") is False for txt, kw in op_calls), mode
    finally:
        einfo.reset()
        ejob.reset(force=True)
        _bot.queue.clear()
        _bot.queue.update(orig_queue)
        _bot.quiet_mode = orig_qm
        _bot.quiet_dashboard = orig_qd
        _bot.quiet_stats = orig_qs
        conf.LOG_CHANNEL = orig_log_ch


@pytest.mark.asyncio
async def test_p1_2_try_delete_and_close_buttons_unwrap_callback_query():
    owner_id = int(conf.OWNER.split()[0])
    inner_msg = SimpleNamespace(delete=AsyncMock())
    # Real CallbackQuery has no .delete attribute
    query = SimpleNamespace(from_user=SimpleNamespace(id=owner_id), message=inner_msg, data=b"dsk_x")
    assert not hasattr(query, "delete")

    await msg_utils.try_delete(query)
    assert inner_msg.delete.await_count == 1

    with patch.object(media_tools, "safe_callback_answer", AsyncMock()):
        inner_msg.delete.reset_mock()
        await media_tools.disk_callback(None, query)
        assert inner_msg.delete.await_count == 1

        inner_msg.delete.reset_mock()
        query_fail = SimpleNamespace(from_user=SimpleNamespace(id=owner_id), message=inner_msg, data=b"fail_x")
        await media_tools.failed_callback(None, query_fail)
        assert inner_msg.delete.await_count == 1


@pytest.mark.asyncio
async def test_p1_3_download_startup_edit_uses_pyrogram_parse_mode(tmp_path):
    edit_calls = []

    class _StrictPyroMsg:
        def __init__(self):
            self.id = 42
            self.chat = SimpleNamespace(id=-1001)
            self.photo = False

        async def edit(self, text, parse_mode=None, **kwargs):
            return await self.edit_text(text, parse_mode=parse_mode, **kwargs)

        async def edit_text(self, text, parse_mode=None, **kwargs):
            assert parse_mode == ParseMode.HTML, f"Expected ParseMode.HTML, got {parse_mode!r}"
            edit_calls.append((text, parse_mode))
            return self

    status_msg = _StrictPyroMsg()
    media_target = SimpleNamespace(id=77, media="DOCUMENT", document=SimpleNamespace(file_id="fid_1", file_name="ep.mkv"))

    out_path = tmp_path / "ep.mkv"
    out_path.write_bytes(b"video")

    dl = Downloader(sender=123, _id="-1001:42", folder=str(tmp_path) + "/")
    with (
        patch.object(dl, "log_download", AsyncMock()),
        patch.object(dl, "clean_download", AsyncMock()),
        patch("bot.workers.downloaders.download.pyro.download_media", AsyncMock(return_value=str(out_path))),
    ):
        res = await dl.start("ep.mkv", 0, media_target, status_msg)

    assert res == str(out_path)
    assert len(edit_calls) == 1
    assert "Downloading a file" in edit_calls[0][0]


@pytest.mark.asyncio
async def test_p1_4_bc_msg_html_preserves_underscores_and_entimer_parse_safe():
    sent_payloads = []

    async def _fake_send(chat_id, text, **kwargs):
        pm = kwargs.get("parse_mode", ParseMode.DEFAULT)
        parsed = await Parser(None).parse(text, pm)
        sent_payloads.append((chat_id, parsed["message"], pm))
        return SimpleNamespace(id=1, chat=SimpleNamespace(id=chat_id), edit_text=AsyncMock())

    alert_html = (
        "🚨 <b>Low Disk Space Guard Triggered!</b>\n"
        "Free space: <code>1.20 GB</code> (minimum required: <code>2.00 GB</code>)\n\n"
        "Job <code>Show_S01E01__1080p_.mkv</code> was preserved in the queue."
    )
    with patch("bot.utils.msg_utils.pyro.send_message", side_effect=_fake_send):
        msgs = await msg_utils.bc_msg(alert_html, parse_mode="html")

    assert msgs
    assert all(pm == ParseMode.HTML for _, _, pm in sent_payloads)
    assert all("Show_S01E01__1080p_.mkv" in rendered for _, rendered, _ in sent_payloads)

    timer = EnTimer()
    timer.ind_pause = False
    timer.time = 0
    mock_msg = SimpleNamespace(id=9, chat=SimpleNamespace(id=123), edit_text=AsyncMock())
    timer.msg = [mock_msg]

    orig_sleep = asyncio.sleep
    loop_ticks = 0

    async def _timer_sleep(secs):
        nonlocal loop_ticks
        await orig_sleep(0)
        if secs == 1:
            loop_ticks += 1
            if loop_ticks >= 2:
                raise asyncio.CancelledError

    with patch("bot.startup.before.asyncio.sleep", side_effect=_timer_sleep):
        with pytest.raises(asyncio.CancelledError):
            await timer.timer()
    assert mock_msg.edit_text.await_count == 1
    call_args = mock_msg.edit_text.await_args.args
    call_kw = mock_msg.edit_text.await_args.kwargs
    sent_txt = call_kw.get("text", call_args[0] if call_args else "")
    assert call_kw["parse_mode"] == ParseMode.HTML
    assert "<b>Timer ended or cancelled" in sent_txt


@pytest.mark.asyncio
async def test_p1_5_build_failed_view_enforces_telegram_4096_limit():
    orig_failed = list(_bot.failed_jobs)
    try:
        _bot.failed_jobs = [
            {
                "queue_id": (-1001, i),
                "name": f"VeryLongShowTitle_With_Special_<Tags>&Chars_{'X'*180}_{i}.mkv",
                "reason": f"FFmpeg error <stream> & codec failure {'R'*240}",
                "err_type": "ENCODE",
                "timestamp": time.time(),
                "job_entry": [f"show_{i}.mkv", (1, None), ("v1", "norm", ("tg", ""), None, (False, None))],
            }
            for i in range(10)
        ]
        html_text, _ = media_tools._build_failed_view(note="<b>Retry complete.</b>")
        plain_tele, ents_tele = tele_html.parse(html_text)
        parsed_pyro = await Parser(None).parse(html_text, ParseMode.HTML)
        assert len(plain_tele) <= 4096
        assert len(parsed_pyro["message"]) <= 4096
        assert any(getattr(e, "collapsed", False) for e in ents_tele)
    finally:
        _bot.failed_jobs = orig_failed


@pytest.mark.asyncio
async def test_p2_1_mux_failure_and_postmux_validation_record_accurately(tmp_path):
    orig_queue = dict(_bot.queue)
    orig_failed = list(_bot.failed_jobs)
    orig_qm = _bot.quiet_mode
    orig_qs = _bot.quiet_stats
    try:
        owner_id = int(conf.OWNER.split()[0])
        in_file = tmp_path / "in.mkv"
        out_file = tmp_path / "out.mkv"
        mux_tmp = tmp_path / "out [Muxing].mkv"
        in_file.write_bytes(b"0" * 1024)
        out_file.write_bytes(b"1" * 1024)
        mux_tmp.write_bytes(b"2" * 512)

        def _setup_job():
            _bot.queue.clear()
            _bot.queue[(-1001, 55)] = [
                "in.mkv",
                (owner_id, MagicMock(id=55, media=True, empty=False)),
                ("v1", "norm", ("tg", "None"), None, (False, None)),
            ]
            _bot.failed_jobs = []
            _bot.quiet_mode = True
            _bot.quiet_stats = {"ok": 0, "failed": 0, "saved_bytes": 0, "started_at": None, "dashboard_msg": None, "last_dash_edit": 0.0}

        # Case A: mux FFmpeg fails (rc=1) -> records failure & increments quiet failed counter
        _setup_job()
        dl_obj = MagicMock(
            path=str(in_file), is_cancelled=False, download_error=None, dl_info=False,
            start=AsyncMock(return_value=str(in_file)), un_register=MagicMock(), clean_download=AsyncMock(),
        )
        mux_enc = MagicMock(
            process=MagicMock(returncode=1), is_cancelled=False,
            start=AsyncMock(), callback=AsyncMock(), await_completion=AsyncMock(return_value=(b"", b"Muxer error: invalid subtitle track")),
            get_stderr_text=MagicMock(return_value="Muxer error: invalid subtitle track"),
        )
        fake_mux_open = MagicMock()
        fake_mux_open.__enter__.return_value = MagicMock(read=MagicMock(return_value="-map 0"))
        digest_spy = AsyncMock(return_value=None)
        with ExitStack() as stack:
            for p in (
                patch.object(transcode.asyncio, "sleep", AsyncMock()),
                patch.object(transcode, "get_disk_guard_status", return_value={"ok": True, "free_gb": 50.0}),
                patch.object(transcode.tg_gate, "get_cached_user", AsyncMock(return_value=SimpleNamespace(first_name="Owner"))),
                patch.object(transcode.tg_gate, "send_status_message", AsyncMock(return_value=None)),
                patch.object(transcode.tg_gate, "execute", AsyncMock(return_value=None)),
                patch.object(transcode, "downloader", return_value=dl_obj),
                patch.object(transcode, "cache_dl", AsyncMock(return_value=False)),
                patch.object(transcode, "parse", AsyncMock(return_value=("out.mkv", "Show"))),
                patch.object(transcode, "safe_join_under", side_effect=[str(in_file), str(out_file), str(out_file)]),
                patch.object(transcode, "dynamicthumb", AsyncMock(return_value=("Show", "01", "1", "Sub"))),
                patch.object(transcode, "another", AsyncMock(return_value=("ffmpeg -i {} {}", None, None))),
                patch.object(transcode, "validate_input_file", AsyncMock(return_value=(True, None))),
                patch.object(transcode, "get_file_duration", AsyncMock(return_value=120.0)),
                patch.object(transcode, "execute_encode_with_fallback", AsyncMock(return_value=(MagicMock(process=MagicMock(returncode=0), is_cancelled=False), b"", b"", ["ffmpeg"], False))),
                patch.object(transcode, "report_encode_status", AsyncMock()),
                patch.object(transcode, "validate_output_file", AsyncMock(return_value=(True, None))),
                patch.object(transcode, "enpause", AsyncMock()),
                patch.object(transcode, "file_exists", return_value=True),
                patch("builtins.open", return_value=fake_mux_open),
                # The synthetic mux file handle cannot acknowledge an fsync.
                patch.object(transcode, "atomic_write_text", return_value=None),
                patch.object(transcode, "encoder", return_value=mux_enc),
                patch.object(transcode, "_maybe_send_quiet_digest", digest_spy),
                patch.object(transcode, "save2db", AsyncMock()),
            ):
                stack.enter_context(p)
            await transcode.thing()

        assert len(_bot.failed_jobs) == 1
        assert _bot.failed_jobs[0]["err_type"] == "MUX_ERROR"
        assert "Muxer error" in _bot.failed_jobs[0]["reason"]
        assert _bot.quiet_stats["failed"] == 1
        assert digest_spy.await_count == 1

        # Case B: mux succeeds, post-mux validate_output_file fails -> records final_err (not stale out_err=None)
        einfo.reset()
        ejob.reset(force=True)
        _setup_job()
        mux_enc_ok = MagicMock(
            process=MagicMock(returncode=0), is_cancelled=False,
            start=AsyncMock(), callback=AsyncMock(), await_completion=AsyncMock(return_value=(b"", b"")),
        )
        with ExitStack() as stack:
            for p in (
                patch.object(transcode.asyncio, "sleep", AsyncMock()),
                patch.object(transcode, "get_disk_guard_status", return_value={"ok": True, "free_gb": 50.0}),
                patch.object(transcode.tg_gate, "get_cached_user", AsyncMock(return_value=SimpleNamespace(first_name="Owner"))),
                patch.object(transcode.tg_gate, "send_status_message", AsyncMock(return_value=None)),
                patch.object(transcode.tg_gate, "execute", AsyncMock(return_value=None)),
                patch.object(transcode, "downloader", return_value=dl_obj),
                patch.object(transcode, "cache_dl", AsyncMock(return_value=False)),
                patch.object(transcode, "parse", AsyncMock(return_value=("out.mkv", "Show"))),
                patch.object(transcode, "safe_join_under", side_effect=[str(in_file), str(out_file), str(out_file)]),
                patch.object(transcode, "dynamicthumb", AsyncMock(return_value=("Show", "01", "1", "Sub"))),
                patch.object(transcode, "another", AsyncMock(return_value=("ffmpeg -i {} {}", None, None))),
                patch.object(transcode, "validate_input_file", AsyncMock(return_value=(True, None))),
                patch.object(transcode, "get_file_duration", AsyncMock(return_value=120.0)),
                patch.object(transcode, "execute_encode_with_fallback", AsyncMock(return_value=(MagicMock(process=MagicMock(returncode=0), is_cancelled=False), b"", b"", ["ffmpeg"], False))),
                patch.object(transcode, "report_encode_status", AsyncMock()),
                patch.object(transcode, "validate_output_file", AsyncMock(side_effect=[(True, None), (False, "Duration mismatch after mux: 60s")])),
                patch.object(transcode, "enpause", AsyncMock()),
                patch.object(transcode, "file_exists", return_value=True),
                patch("builtins.open", return_value=fake_mux_open),
                # The synthetic mux file handle cannot acknowledge an fsync.
                patch.object(transcode, "atomic_write_text", return_value=None),
                patch.object(transcode, "encoder", return_value=mux_enc_ok),
                patch.object(transcode, "_move_or_copy", create=True),
                patch.object(transcode, "sync_to_async", AsyncMock()),
                patch.object(transcode, "save2db", AsyncMock()),
            ):
                stack.enter_context(p)
            await transcode.thing()

        assert len(_bot.failed_jobs) == 1
        assert _bot.failed_jobs[0]["err_type"] == "OUTPUT_INVALID"
        assert _bot.failed_jobs[0]["reason"] == "Duration mismatch after mux: 60s"
    finally:
        einfo.reset()
        ejob.reset(force=True)
        _bot.queue.clear()
        _bot.queue.update(orig_queue)
        _bot.failed_jobs = orig_failed
        _bot.quiet_mode = orig_qm
        _bot.quiet_stats = orig_qs


@pytest.mark.asyncio
async def test_p2_2_rss_handlers_escape_html_tokens(monkeypatch):
    orig_rss = dict(_bot.rss_dict)
    try:
        owner_id = int(conf.OWNER.split()[0])
        _bot.rss_dict.clear()
        sent_html = []

        async def _capture_reply(text, **kwargs):
            if kwargs.get("parse_mode") == "html":
                plain, _ = tele_html.parse(text)
                sent_html.append(plain)
            return SimpleNamespace(reply=AsyncMock(side_effect=_capture_reply), edit=AsyncMock(side_effect=_capture_reply))

        ev = SimpleNamespace(sender_id=owner_id, reply=AsyncMock(side_effect=_capture_reply))
        fake_feed = SimpleNamespace(
            feed=SimpleNamespace(title="SubsPlease <HEVC> & Raw"),
            entries=[{"title": "Show - 01 <1080p> & Dual", "link": "https://nyaa.si/download/1.torrent", "links": []}],
        )
        # HTML escaping is independent of the real inter-message pacing.
        # Keep both yields, verify their requested durations, and avoid
        # sleeping for three seconds against the mocked Telegram transport.
        real_sleep = asyncio.sleep
        observed_delays = []

        async def fixture_sleep(delay, *args, **kwargs):
            observed_delays.append(delay)
            return await real_sleep(0 if delay in (1, 2) else delay, *args, **kwargs)

        monkeypatch.setattr(manage, "asyncio", SimpleNamespace(**{**vars(asyncio), "sleep": fixture_sleep}))
        with (
            patch.object(manage, "get_html", AsyncMock(return_value="<rss/>")),
            patch.object(manage, "feedparse", return_value=fake_feed),
            patch.object(manage, "save2db2", AsyncMock()),
            patch.object(manage, "logger", AsyncMock()),
            patch.object(manage, "scheduler", SimpleNamespace(state=1, running=True)),
        ):
            await manage.rss_sub(ev, '-c /l -t "<AnimeFeed>" https://nyaa.si/?page=rss&c=1_2', None)
            await manage.rss_get(ev, "<AnimeFeed> 1", None)
            await manage.rss_list(ev, "", None)

        combined = "\n".join(sent_html)
        assert "<AnimeFeed>" in combined
        assert "SubsPlease <HEVC> & Raw" in combined
        assert "https://nyaa.si/?page=rss&c=1_2" in combined
        assert "Show - 01 <1080p> & Dual" in combined
        assert observed_delays == [2, 1]
    finally:
        _bot.rss_dict.clear()
        _bot.rss_dict.update(orig_rss)


@pytest.mark.asyncio
async def test_p2_3_low_disk_paused_resets_after_recovery():
    enc = Encoder("1:1", SimpleNamespace(id=123), event=MagicMock(), log=None, duration=100.0)
    enc.process = SimpleNamespace(pid=99999, returncode=None)
    enc._start_time = time.time() - 10
    enc._last_disk_check_mono = -100.0
    enc._last_disk_alert_mono = -100.0
    enc._check_stall = MagicMock(return_value=False)
    enc._signal_process_tree = MagicMock(return_value=True)
    enc.refresh_progress_card = AsyncMock()
    enc._format_progress_messages = MagicMock(return_value=("card", None))

    pause_calls = []
    orig_pause = enc.pause

    def _track_pause():
        pause_calls.append(True)
        return orig_pause()

    enc.pause = _track_pause

    statuses = [
        {"ok": False, "free_gb": 0.4},  # 1st drop -> triggers pause #1
        {"ok": True, "free_gb": 5.0},   # disk recovered after resume -> resets latch
        {"ok": False, "free_gb": 0.3},  # 2nd drop -> triggers pause #2
    ]

    orig_sleep = asyncio.sleep
    sleep_iters = 0

    async def _sleep_step(_interval):
        nonlocal sleep_iters
        await orig_sleep(0)
        sleep_iters += 1
        if len(pause_calls) == 1:
            # Simulate user clicking Resume before next check
            enc._is_paused = False
        if not statuses or sleep_iters >= 10:
            enc.process.returncode = 0

    mono_counter = 0

    def _fake_mono():
        nonlocal mono_counter
        val = mono_counter * 65.0
        mono_counter += 1
        return val

    def _next_disk(**_kw):
        res = statuses.pop(0) if statuses else {"ok": True, "free_gb": 5.0}
        return res

    with (
        patch("bot.utils.os_utils.get_disk_guard_status", side_effect=_next_disk),
        patch("bot.utils.msg_utils.reply_message", AsyncMock()),
        patch("bot.workers.encoders.encode.tg_gate.safe_edit_message", AsyncMock(return_value=None)),
        patch("bot.workers.encoders.encode.asyncio.sleep", side_effect=_sleep_step),
        patch("bot.workers.encoders.encode.time.monotonic", side_effect=_fake_mono),
    ):
        await enc._watchdog()

    assert len(pause_calls) == 2
