"""Regression tests for Stage 4 (REM-09): prefetch ownership, collisions, Turbo, upload, RSS, shutdown & turn cleanup."""

import ast
import asyncio
import contextlib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiohttp import web

from bot.config import _bot, conf
from bot.utils import bot_utils, msg_utils, rss_utils
from bot.workers.auto import transcode
from bot.workers.downloaders import dl_helpers
from bot.workers.encoders.encode import (
    _ACTIVE_ENCODERS,
    Encoder,
    register_encoder,
    unregister_encoder,
)
from bot.workers.handlers import manage, rebut
from bot.workers.handlers import queue as queue_handler
from bot.workers.uploaders.coordinator import UploadResult, UploadStageResult
from bot.workers.uploaders.turbo import _SOCK_READ_TIMEOUT_S, upload_to_turbo_direct
from bot.workers.uploaders.upload import Uploader

# ---------------------------------------------------------------------------
# P1-A1: Prefetch ownership & cleanup on queue removal
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_a1_prefetch_ownership_and_cancel_on_clearqueue(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "downloads").mkdir()

    blocker = asyncio.Event()
    started = asyncio.Event()
    temp_file = tmp_path / "downloads" / "next_ep.mkv.temp"
    temp_file.write_bytes(b"partial")

    async def slow_download(*args, **kwargs):
        started.set()
        try:
            await blocker.wait()
        except asyncio.CancelledError:
            # Simulate a downloader releasing resources asynchronously.
            # A timer independent of asyncio.sleep also remains active
            # while the command's own sleep is mocked.
            cleaned = asyncio.Event()
            handle = asyncio.get_running_loop().call_later(0.05, cleaned.set)
            try:
                await cleaned.wait()
            finally:
                handle.cancel()
            raise
        return str(tmp_path / "downloads" / "next_ep.mkv")

    k_active = (-1001, 1)
    k_target = (-1001, 2)
    _bot.queue.clear()
    _bot.queue[k_active] = ["active.mkv", (123456789, None), (None, None, ("tg", "None"), None, (False, None))]
    _bot.queue[k_target] = ["next_ep.mkv", (123456789, None), (None, None, ("tg", "None"), None, (False, None))]

    with patch("bot.workers.downloaders.dl_helpers.pyro.download_media", side_effect=slow_download):
        task = await dl_helpers.download2("downloads/next_ep.mkv", "file_id_2", target_qid=k_target)
        assert task is not None
        await asyncio.wait_for(started.wait(), timeout=2)
        assert not task.done()

        # Non-matching key must NOT cancel k_target's prefetch
        assert dl_helpers.cancel_prefetch(target_qid=(-1001, 999)) is False
        assert not task.done()

        # Removing k_target via clearqueue MUST cancel its prefetch & remove temp file
        ev = MagicMock(sender_id=123456789, chat_id=-1001, id=99)
        ev.reply = AsyncMock()
        ev.delete = AsyncMock()
        with patch("bot.workers.handlers.queue.save2db", AsyncMock()), \
             patch("bot.workers.handlers.queue.asyncio.sleep", AsyncMock()):
            await queue_handler.clearqueue(ev, "1", None)

        # Cancellation is asynchronous; wait for the original task to
        # settle without cancelling it ourselves on a timeout.
        done, pending = await asyncio.wait({task}, timeout=2)
        assert done == {task} and not pending
        assert not temp_file.exists()
        assert _bot.cached is False
    _bot.queue.clear()


# ---------------------------------------------------------------------------
# P1-A2: Non-blocking FFmpeg overwrite policy & retry accounting
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_a2_nonblocking_ffmpeg_stdin_and_overwrite_flag():
    tmpl_no_y = 'ffmpeg -i {} -c:v libx265 {}'
    argv = transcode._build_ffmpeg_exec(tmpl_no_y, "downloads/in.mkv", "encode/out.mkv")
    assert argv[-1] == "-y"

    tmpl_keep_n = 'ffmpeg -i {} -c:v libx265 {} -n'
    argv_n = transcode._build_ffmpeg_exec(tmpl_keep_n, "downloads/in.mkv", "encode/out.mkv")
    assert "-n" in argv_n and "-y" not in argv_n

    mock_proc = MagicMock(pid=111)
    mock_proc.stdout = AsyncMock()
    mock_proc.stdout.read.return_value = b""
    mock_proc.stderr = AsyncMock()
    mock_proc.stderr.read.return_value = b""
    enc = Encoder("p1a2_stdin")
    with patch("asyncio.create_subprocess_exec", AsyncMock(return_value=mock_proc)) as mock_exec:
        await enc.start(["ffmpeg", "-i", "in.mkv", "out.mkv"])
    assert mock_exec.call_args.kwargs.get("stdin") == asyncio.subprocess.DEVNULL
    unregister_encoder("p1a2_stdin")


# ---------------------------------------------------------------------------
# P1-A3: Turbo socket read timeout, HTTP 429 retryability & cancellation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_a3_turbo_429_retries_and_cancel_check(aiohttp_server, tmp_path):
    assert _SOCK_READ_TIMEOUT_S > 0 and _SOCK_READ_TIMEOUT_S <= 300

    sample = tmp_path / "video.mp4"
    sample.write_bytes(b"TURBO_DATA" * 64)

    attempts = {"count": 0}

    async def handle_server(request):
        return web.json_response({"result": f"https://{request.host}/upload_here"})

    async def handle_upload(request):
        attempts["count"] += 1
        if attempts["count"] == 1:
            return web.json_response(
                {"msg": "rate limited"},
                status=429,
                headers={"Retry-After": "1"},
            )
        return web.json_response({"videoID": "vid_after_429", "title": "video.mp4"})

    app = web.Application()
    app.router.add_get("/uploadserver", handle_server)
    app.router.add_post("/upload_here", handle_upload)
    server = await aiohttp_server(app)
    base_url = str(server.make_url("/")).rstrip("/")

    from bot.web import intake as _intake
    from bot.workers.uploaders import turbo as _turbo_mod

    orig_resolve = _intake.resolve_and_validate_public_http_url
    orig_get_session = _turbo_mod.get_http_session

    async def _test_resolve(url, **kw):
        if str(url).startswith(("http://127.0.0.1:", "https://127.0.0.1:")):
            return url
        return await orig_resolve(url, **kw)

    class _LoopbackSessionProxy:
        def __init__(self, inner):
            self._inner = inner

        def get(self, url, **kw):
            return self._inner.get(url, **kw)

        def post(self, url, **kw):
            if str(url).startswith("https://127.0.0.1:"):
                url = "http://" + str(url)[len("https://"):]
            return self._inner.post(url, **kw)

    async def _test_get_session():
        return _LoopbackSessionProxy(await orig_get_session())

    with patch.object(conf, "TURBO_API_KEY", "test_key"), \
         patch.object(_intake, "resolve_and_validate_public_http_url", _test_resolve), \
         patch.object(_turbo_mod, "get_http_session", _test_get_session), \
         patch("bot.workers.uploaders.turbo.asyncio.sleep", AsyncMock()):
        res = await upload_to_turbo_direct(str(sample), api_base=base_url)
    assert res.success is True
    assert res.video_id == "vid_after_429"
    assert attempts["count"] == 2

    # Cancellation stops immediately before hitting network
    with patch.object(conf, "TURBO_API_KEY", "test_key"):
        cancelled_res = await upload_to_turbo_direct(
            str(sample), api_base=base_url, cancel_check=lambda: True
        )
    assert cancelled_res.success is False
    assert cancelled_res.state == "CANCELLED"
    assert cancelled_res.retryable is False


# ---------------------------------------------------------------------------
# NEW-06: Upload status.json fault tolerance & FloodWait cancel check
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_new06_upload_corrupt_status_json_and_floodwait_cancel(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "downloads").mkdir()
    (tmp_path / "downloads" / "status.json").write_text("{corrupt json")

    up = Uploader(sender=123456789, _id="chat:1")
    app = MagicMock()
    msg = MagicMock()
    with patch("bot.workers.uploaders.upload.edit_progress_message", AsyncMock()):
        # Must not crash on invalid JSON
        await up.progress_for_pyrogram(50, 100, app, "Up", msg, 0.0, "info")

    # Cancel during FloodWait must abort immediately without sleeping/retrying
    from pyrogram import errors as pyro_errors

    up2 = Uploader(sender=123456789, _id="chat:2")
    src_vid = tmp_path / "out.mkv"
    src_vid.write_bytes(b"\x00" * 100)

    async def fake_reply_video(*a, **kw):
        up2.is_cancelled = True
        raise pyro_errors.FloodWait(10)

    target_msg = MagicMock()
    target_msg.reply_video = AsyncMock(side_effect=fake_reply_video)

    with patch("bot.workers.uploaders.upload.get_video_metadata", AsyncMock(return_value=(10, 640, 360))), \
         patch("bot.workers.uploaders.upload.prepare_thumbnail", AsyncMock(return_value=None)), \
         patch("bot.workers.uploaders.upload.edit_message", AsyncMock()), \
         patch("bot.workers.uploaders.upload.tg_gate.record_flood_wait", AsyncMock()), \
         patch("bot.workers.uploaders.upload.asyncio.sleep", AsyncMock()) as mock_sleep:
        res = await up2.upload_video("cap", str(src_vid), "fm", 123, target_msg, MagicMock(), None)

    assert res is None
    assert "cancelled" in (up2.upload_error or "").lower()
    mock_sleep.assert_not_awaited()


# ---------------------------------------------------------------------------
# NEW-07: dump_task lifecycle awaits/cancels before clean_download
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_new07_dump_task_cancelled_before_clean_download(healthy_pipeline_disk):
    q_key = (-1001, 50)
    src_msg = MagicMock(empty=False, media="video")
    _bot.queue.clear()
    _bot.queue[q_key] = ["ep1.mkv", (123456789, src_msg), (None, None, ("tg", "None"), None, (False, "https://example.com/v.mkv"))]
    transcode._job_attempts.clear()

    order = []
    dump_started = asyncio.Event()
    dump_cancelled = False
    real_sleep = asyncio.sleep

    async def slow_dump(*args, **kwargs):
        nonlocal dump_cancelled
        dump_started.set()
        try:
            await real_sleep(60)
        except asyncio.CancelledError:
            dump_cancelled = True
            order.append("dump_cancelled")
            raise

    dl_mock = MagicMock(is_cancelled=False, download_error=None, path="downloads/ep1.mkv")
    dl_mock.start = AsyncMock(return_value="downloads/ep1.mkv")

    async def clean_dl():
        order.append("clean_download")

    dl_mock.clean_download = clean_dl

    enc_mock = MagicMock(process=SimpleNamespace(returncode=0))
    enc_mock.start = AsyncMock()
    enc_mock.callback = AsyncMock()

    async def enc_complete():
        await real_sleep(0.01)
        return b"", b""

    enc_mock.await_completion = enc_complete

    upload_res = UploadStageResult(
        telegram=UploadResult(destination="telegram", success=False, error="Upload failed", retryable=False),
        turbo=None,
    )

    real_wait_for = asyncio.wait_for

    async def fast_wait_for(aw, timeout=None):
        # Force timeout on shielded dump_task without blocking 30s
        if not dump_started.is_set():
            await real_sleep(0.01)
        if timeout == 30:
            raise TimeoutError()
        return await real_wait_for(aw, timeout=timeout)

    patches = [
        patch.object(conf, "DUMP_LEECH", True),
        patch("bot.workers.auto.transcode.get_next_processable_job", return_value=(q_key, _bot.queue[q_key])),
        patch("bot.workers.auto.transcode.get_var", return_value=False),
        patch("bot.workers.auto.transcode.asyncio.sleep", AsyncMock()),
        patch("bot.workers.auto.transcode.tg_gate.send_status_message", AsyncMock(return_value=MagicMock(chat=SimpleNamespace(id=-1001), id=51))),
        patch("bot.workers.auto.transcode.tg_gate.get_cached_user", AsyncMock(return_value=SimpleNamespace(id=123456789, first_name="Owner", mention=lambda **k: "@o"))),
        patch("bot.workers.auto.transcode.tg_gate.safe_edit_message", AsyncMock()),
        patch("bot.workers.auto.transcode.downloader", return_value=dl_mock),
        patch("bot.workers.auto.transcode.parse", AsyncMock(return_value=("ep1_out.mkv", "ep1_meta"))),
        patch("bot.workers.auto.transcode.dynamicthumb", AsyncMock(return_value=("Show", "1", None, "GRP"))),
        patch("bot.workers.auto.transcode.pos_in_stm", AsyncMock(return_value=(None, None))),
        patch("bot.workers.auto.transcode.validate_input_file", AsyncMock(return_value=(True, None))),
        patch("bot.workers.auto.transcode.get_file_duration", AsyncMock(return_value=10.0)),
        patch("bot.workers.auto.transcode.validate_output_file", AsyncMock(return_value=(True, None))),
        patch("bot.workers.auto.transcode.custcap", AsyncMock(return_value="cap")),
        patch("bot.workers.auto.transcode.encoder", return_value=enc_mock),
        patch("bot.workers.auto.transcode.upload_to_all", AsyncMock(return_value=upload_res)),
        patch("bot.workers.auto.transcode.ejob.pending", side_effect=["ffmpeg.txt", None, None, None]),
        patch("bot.workers.auto.transcode.ejob.get_template", return_value="ffmpeg -i {} -c copy {}"),
        patch("bot.workers.auto.transcode.dumpdl", side_effect=slow_dump),
        patch("bot.workers.auto.transcode.asyncio.wait_for", side_effect=fast_wait_for),
        patch("bot.workers.auto.transcode.edit_message", AsyncMock()),
        patch("bot.workers.auto.transcode.save2db", AsyncMock()),
        patch("bot.workers.auto.transcode.s_remove"),
    ]
    with contextlib.ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        await transcode.thing()

    assert dump_cancelled is True
    assert order == ["dump_cancelled", "clean_download"]
    _bot.queue.clear()


# ---------------------------------------------------------------------------
# P1-A7: RSS_CHAT="0", empty feed, inf+exf single increment, rss_dict_lock
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_a7_rss_zero_chat_empty_feed_and_no_double_increment(monkeypatch):
    monkeypatch.setattr("bot.web.intake.resolve_and_validate_public_http_url", AsyncMock(side_effect=lambda url, **kw: url))
    # 1. RSS_CHAT = "0" must remove only the RSS job (never shut down shared scheduler)
    with patch.object(conf, "RSS_CHAT", "0"), \
         patch("bot.utils.rss_utils.scheduler") as mock_sched:
        await rss_utils.rss_monitor()
    mock_sched.remove_job.assert_called_once_with(rss_utils.RSS_JOB_ID)
    mock_sched.shutdown.assert_not_called()

    # 2. Entry failing both inf and exf only increments feed_count once (next item NOT skipped)
    _bot.rss_dict.clear()
    _bot.rss_dict["Show"] = {
        "link": "https://example.com/rss",
        "last_feed": "https://example.com/old",
        "last_title": "Old",
        "chat": [None],
        "command": "/l",
        "direct": False,
        "inf": [["1080p"]],
        "exf": [["camrip"]],
        "paused": False,
        "allow_rss_spam": True,
    }
    _bot.rss_ran_once = True

    fake_entries = [
        {"title": "Show - 03 [CAMRip 720p]", "link": "https://example.com/3"},
        {"title": "Show - 02 [1080p]", "link": "https://example.com/2"},
        {"title": "Old", "link": "https://example.com/old"},
    ]
    fake_feed = SimpleNamespace(entries=fake_entries)
    sent_feeds = []

    async def fake_send_rss(msg, chat):
        sent_feeds.append(msg)

    with patch.object(conf, "RSS_CHAT", "-100123"), \
         patch("bot.utils.rss_utils.get_html", AsyncMock(return_value="<rss/>")), \
         patch("bot.utils.rss_utils.feedparse", return_value=fake_feed), \
         patch("bot.utils.rss_utils.send_rss", side_effect=fake_send_rss), \
         patch("bot.utils.rss_utils.save2db2", AsyncMock()), \
         patch("bot.utils.rss_utils.asyncio.sleep", AsyncMock()):
        await rss_utils.rss_monitor()

    # Episode 02 MUST NOT be skipped!
    assert sent_feeds == ["/l https://example.com/2"]

    # 3. Empty feed guard does not crash
    empty_feed = SimpleNamespace(entries=[])
    with patch.object(conf, "RSS_CHAT", "-100123"), \
         patch("bot.utils.rss_utils.get_html", AsyncMock(return_value="<rss/>")), \
         patch("bot.utils.rss_utils.feedparse", return_value=empty_feed), \
         patch("bot.utils.rss_utils.scheduler"):
        await rss_utils.rss_monitor()

    # 4. manage.del_rss safely deletes under rss_dict_lock
    ev_del = MagicMock(sender_id=123456789)
    ev_del.reply = AsyncMock()
    with patch("bot.workers.handlers.manage.save2db2", AsyncMock()), \
         patch("bot.workers.handlers.manage.logger", AsyncMock()):
        await manage.del_rss(ev_del, "Show", None)
    assert "Show" not in _bot.rss_dict


# ---------------------------------------------------------------------------
# P1-A9 & P1-A11: rebut en_upload makedirs + bounded retries, en_rename turn cancel
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_a9_and_p1_a11_en_upload_makedirs_and_en_rename_turn_cancel(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    src = tmp_path / "source.mp4"
    src.write_bytes(b"video")

    # P1-A9: --mkv copies to downloads2/{chat}:{id}/ with os.makedirs (no FileNotFoundError)
    ev = MagicMock(sender_id=123456789, chat_id=-1001, id=88, reply_to=None)
    reply_msg = MagicMock(chat=SimpleNamespace(id=-1001), id=89, delete=AsyncMock())
    client = MagicMock(get_messages=AsyncMock(return_value=MagicMock(reply=AsyncMock(return_value=reply_msg))))

    mock_uploader_inst = MagicMock(is_cancelled=False, upload_error=None)
    mock_uploader_inst.start = AsyncMock(return_value=MagicMock())
    with patch("bot.workers.handlers.rebut.reply_message", AsyncMock(return_value=reply_msg)), \
         patch("bot.workers.handlers.rebut.edit_message", AsyncMock()), \
         patch("bot.workers.handlers.rebut.uploader", return_value=mock_uploader_inst), \
         patch("bot.workers.handlers.rebut.asyncio.sleep", AsyncMock()):
        await rebut.en_upload(ev, '-f "source.mp4" --mkv', client)
    mock_uploader_inst.start.assert_awaited_once()
    assert mock_uploader_inst.start.call_args[0][1].endswith(".mkv")

    # P1-A11: en_rename aborts before download if wait_for_turn returns False & cleans turn_id
    ev_ren = MagicMock(sender_id=123456789, chat_id=-1001, id=77, is_reply=True)
    rep_ren = MagicMock(id=76, text=None, video=True, document=None)
    rep_ren.file = SimpleNamespace(name="ep1.mkv")
    rep_ren.reply = AsyncMock(return_value=MagicMock())
    ev_ren.get_reply_message = AsyncMock(return_value=rep_ren)
    client_ren = MagicMock(get_messages=AsyncMock(return_value=rep_ren))

    with patch("bot.workers.handlers.rebut.parse", AsyncMock(return_value=("ep1.mkv", "ep1.mkv"))), \
         patch("bot.workers.handlers.rebut.waiting_for_turn", return_value=True), \
         patch("bot.workers.handlers.rebut.wait_for_turn", AsyncMock(return_value=False)), \
         patch("bot.workers.handlers.rebut.downloader") as mock_dl_cls:
        await rebut.en_rename(ev_ren, "ep1.mkv", client_ren)
    mock_dl_cls.assert_not_called()
    assert "-1001:77" not in msg_utils.turn()

    # P1-A9: Folder en_upload caps BadRequest retries at 3 instead of looping infinitely
    from pyrogram import errors as pyro_errors

    up_dir = tmp_path / "batch_folder"
    up_dir.mkdir()
    (up_dir / "item.mkv").write_bytes(b"video_bytes")
    ev_dir = MagicMock(sender_id=123456789, chat_id=-1001, id=95, reply_to=None)
    ev_dir.reply = AsyncMock(return_value=MagicMock(chat_id=-1001, id=96, delete=AsyncMock()))
    chain_m = MagicMock(chat=SimpleNamespace(id=-1001), id=97)
    chain_m.reply = AsyncMock(side_effect=pyro_errors.BadRequest("BAD_REQUEST"))
    dir_client = MagicMock(get_messages=AsyncMock(return_value=chain_m))

    with patch("bot.workers.handlers.rebut.edit_message", AsyncMock()), \
         patch("bot.workers.handlers.rebut.reply_message", AsyncMock()) as mock_rep, \
         patch("bot.workers.handlers.rebut.asyncio.sleep", AsyncMock()):
        await rebut.en_upload(ev_dir, "batch_folder", dir_client)
    assert chain_m.reply.await_count == 3
    assert any("failed cleanly" in str(c) for c in mock_rep.call_args_list)


# ---------------------------------------------------------------------------
# P1-A10: Graceful on_termination & fatal startup re-raise in __main__.py
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_a10_graceful_termination_and_main_startup_failfast():
    from bot.startup import after

    after._terminating = False
    mock_enc = MagicMock()
    mock_enc._force_kill = AsyncMock()
    register_encoder("term_test", mock_enc)

    bg_done = False

    async def dummy_bg():
        nonlocal bg_done
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            bg_done = True
            raise

    bot_utils.track_background_task(dummy_bg(), name="test_bg_term")

    with patch("bot.startup.after.tg_gate.execute", AsyncMock()), \
         patch("bot.startup.after.cancel_prefetch", return_value=True) as mock_cpref, \
         patch("bot.startup.after.scheduler") as mock_sched, \
         patch("bot.startup.after.pyro") as mock_pyro, \
         patch("bot.startup.after.tele") as mock_tele:
        mock_sched.running = True
        mock_sched.shutdown = MagicMock()
        mock_pyro.stop = AsyncMock()
        mock_tele.disconnect = AsyncMock()

        await after.on_termination(exit_process=False)
        # Re-entrant second call is ignored
        await after.on_termination(exit_process=False)

    mock_enc._force_kill.assert_awaited_once()
    assert bg_done is True
    mock_cpref.assert_called_once_with(force=True)
    mock_sched.shutdown.assert_called_once_with(wait=False)
    mock_pyro.stop.assert_awaited_once()
    assert not _ACTIVE_ENCODERS
    after._terminating = False

    # AST verify __main__.py does not swallow client startup errors
    main_src = Path("bot/__main__.py").read_text(encoding="utf-8")
    tree = ast.parse(main_src)
    found_reraise = False
    for node in ast.walk(tree):
        if isinstance(node, ast.Try):
            for handler in node.handlers:
                if any(isinstance(stmt, ast.Raise) for stmt in handler.body):
                    found_reraise = True
    assert found_reraise is True
