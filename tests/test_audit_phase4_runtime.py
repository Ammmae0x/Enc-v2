"""Phase 4 regression tests: RSS scheduler isolation, download/temp cleanup, subprocesses, tg_gate, public_http."""

from __future__ import annotations

import asyncio
import os
import signal
import sys
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiohttp import web

from bot.config import _bot, conf
from bot.utils import os_utils, public_http, rss_utils, tg_gate
from bot.workers.downloaders.download import Downloader
from bot.workers.uploaders import dump as dump_mod
from bot.workers.uploaders.turbo import upload_to_turbo_direct


@pytest.mark.asyncio
async def test_f14_rss_no_chat_and_empty_and_fetch_error_do_not_stop_shared_scheduler(monkeypatch):
    fake_sched = MagicMock()
    fake_sched.running = True
    monkeypatch.setattr(rss_utils, "scheduler", fake_sched)
    monkeypatch.setattr(conf, "RSS_CHAT", "0")

    await rss_utils.rss_monitor()
    fake_sched.shutdown.assert_not_called()
    fake_sched.pause.assert_not_called()
    fake_sched.remove_job.assert_called_once_with(rss_utils.RSS_JOB_ID)

    fake_sched.reset_mock()
    monkeypatch.setattr(conf, "RSS_CHAT", "-100123")
    monkeypatch.setattr(_bot, "rss_dict", {})

    await rss_utils.rss_monitor()
    fake_sched.shutdown.assert_not_called()
    fake_sched.pause.assert_not_called()
    fake_sched.pause_job.assert_called_once_with(rss_utils.RSS_JOB_ID)

    fake_sched.reset_mock()
    monkeypatch.setattr(
        _bot,
        "rss_dict",
        {"feed1": {"link": "https://feeds.example.com/rss.xml", "paused": False, "command": "/l", "chat": -100123}},
    )
    monkeypatch.setattr(rss_utils, "get_html", AsyncMock(return_value=None))
    tok = "rss-lease-tok"
    monkeypatch.setattr(rss_utils, "acquire_pause_lease", MagicMock(return_value=tok))
    rel = AsyncMock()
    monkeypatch.setattr(rss_utils, "release_pause_lease", rel)

    await rss_utils.rss_monitor()
    fake_sched.shutdown.assert_not_called()
    fake_sched.pause.assert_not_called()
    fake_sched.pause_job.assert_not_called()
    rel.assert_awaited_once_with(tok)


@pytest.mark.asyncio
async def test_f14_rss_retains_cursor_when_send_fails(monkeypatch):
    fake_sched = MagicMock()
    monkeypatch.setattr(rss_utils, "scheduler", fake_sched)
    monkeypatch.setattr(conf, "RSS_CHAT", "-100123")
    monkeypatch.setattr(_bot, "rss_ran_once", True)
    monkeypatch.setattr(
        _bot,
        "rss_dict",
        {
            "feed1": {
                "link": "https://feeds.example.com/rss.xml",
                "paused": False,
                "command": "/l",
                "chat": -100123,
                "last_feed": "https://feeds.example.com/old",
                "last_title": "Old",
            }
        },
    )
    fake_rss = SimpleNamespace(
        entries=[
            {"title": "New Ep", "link": "https://feeds.example.com/new"},
            {"title": "Old", "link": "https://feeds.example.com/old"},
        ]
    )
    monkeypatch.setattr(rss_utils, "get_html", AsyncMock(return_value="<rss/>"))
    monkeypatch.setattr(rss_utils, "feedparse", lambda _html: fake_rss)
    monkeypatch.setattr(
        "bot.web.intake.resolve_and_validate_public_http_url",
        AsyncMock(side_effect=lambda u, **_: u),
    )
    monkeypatch.setattr(rss_utils, "send_rss", AsyncMock(return_value=None))
    save_mock = AsyncMock(return_value=True)
    monkeypatch.setattr(rss_utils, "save2db2", save_mock)
    monkeypatch.setattr(rss_utils, "acquire_pause_lease", MagicMock(return_value="tok"))
    monkeypatch.setattr(rss_utils, "release_pause_lease", AsyncMock())

    await rss_utils.rss_monitor()
    save_mock.assert_not_awaited()
    assert _bot.rss_dict["feed1"]["last_feed"] == "https://feeds.example.com/old"


@pytest.mark.asyncio
async def test_f14_manage_rss_resume_does_not_call_scheduler_start(monkeypatch):
    fake_sched = MagicMock()
    fake_sched.running = True
    fake_sched.get_job.return_value = object()
    monkeypatch.setattr(rss_utils, "scheduler", fake_sched)

    rss_utils.resume_rss_job()
    fake_sched.resume_job.assert_called_once_with(rss_utils.RSS_JOB_ID)
    fake_sched.start.assert_not_called()

    # Also verify manage_rss compiles cleanly (no IndentationError)
    import importlib

    mod = importlib.import_module("bot.workers.handlers.manage_rss")
    assert hasattr(mod, "rss_sub")
    assert hasattr(mod, "rss_editor")


@pytest.mark.asyncio
async def test_f15_clean_download_removes_direct_http_files_when_uri_gid_none(tmp_path):
    target = tmp_path / "video.mkv"
    temp_f = tmp_path / "video.mkv.temp"
    part_f = tmp_path / "video.mkv.part"
    for p in (target, temp_f, part_f):
        p.write_bytes(b"abc")

    dl = Downloader.__new__(Downloader)
    dl.qbit = False
    dl.dl_info = False
    dl.yt_height = None
    dl.uri = "https://cdn.example.com/video.mkv"
    dl.uri_gid = None
    dl.path = str(target)

    with patch("bot.workers.downloaders.download.rm_leech_file") as mock_rm:
        await dl.clean_download()
        mock_rm.assert_not_called()

    assert not target.exists()
    assert not temp_f.exists()
    assert not part_f.exists()


@pytest.mark.asyncio
async def test_f27_enshell_process_group_devnull_and_killpg_on_cancel(monkeypatch):
    captured = {}
    killed = []

    class FakeProc:
        pid = 42424
        returncode = None

        def __init__(self):
            self.stdout = self
            self.stderr = self
            self._gate = asyncio.Event()

        async def read(self, _n):
            await self._gate.wait()
            return b""

        async def wait(self):
            self.returncode = -9
            return -9

        def kill(self):
            killed.append(("kill", self.pid))
            self._gate.set()

    async def fake_exec(*args, **kwargs):
        captured.update(kwargs)
        return FakeProc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(os, "getpgid", lambda pid: 9999)
    monkeypatch.setattr(os, "killpg", lambda pgid, sig: killed.append(("killpg", pgid, sig)))

    task = asyncio.create_task(os_utils.enshell([sys.executable, "-c", "pass"]))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert captured.get("stdin") == asyncio.subprocess.DEVNULL
    assert captured.get("start_new_session") is True
    assert ("killpg", 9999, signal.SIGKILL) in killed


def test_f27_orphan_cleanup_prefixes_and_min_age_dirs(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("bot.utils.queue_utils.get_protected_runtime_paths", lambda **_: set())
    monkeypatch.setattr("bot.utils.queue_utils.is_any_stage_active", lambda: False)

    temp = tmp_path / "temp"
    temp.mkdir()
    old_t = time.time() - 7200
    for name in ("gal_1", "sample_2", "sheet_3", "fpool_4", "hs_job_5", "cmp_6", "owner_backup_7", "keep_other"):
        d = temp / name
        d.mkdir()
        (d / "f.bin").write_bytes(b"x")
        os.utime(d, (old_t, old_t))

    removed, _ = os_utils.cleanup_safe_temp_files(max_age_s=3600)
    assert removed == 7
    assert (temp / "keep_other").exists()
    for name in ("gal_1", "sample_2", "sheet_3", "fpool_4", "hs_job_5", "cmp_6", "owner_backup_7"):
        assert not (temp / name).exists()

    enc = tmp_path / "encode"
    enc.mkdir()
    fresh_dir = enc / "fresh_job"
    fresh_dir.mkdir()
    (fresh_dir / "a.bin").write_bytes(b"x")
    stale_dir = enc / "stale_job"
    stale_dir.mkdir()
    (stale_dir / "b.bin").write_bytes(b"y")
    os.utime(stale_dir, (old_t, old_t))

    removed_ws, _ = os_utils.clean_inactive_workspace_dirs((str(enc),), min_age=3600)
    assert removed_ws == 1
    assert fresh_dir.exists()
    assert not stale_dir.exists()


@pytest.mark.asyncio
async def test_f27_turbo_caps_oversized_non_json_error_body(tmp_path, monkeypatch):
    sample = tmp_path / "clip.mp4"
    sample.write_bytes(b"0" * 64)

    app = web.Application()
    async def handle_server(request):
        return web.json_response({"result": f"https://{request.host}/upload"})

    async def handle_upload(request):
        reader = await request.multipart()
        while (part := await reader.next()) is not None:
            await part.read()
        return web.Response(status=400, text="X" * 512_000, content_type="text/html")

    app.router.add_get("/uploadserver", handle_server)
    app.router.add_post("/upload", handle_upload)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    base_url = f"http://127.0.0.1:{port}"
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

    try:
        monkeypatch.setattr(conf, "TURBO_API_KEY", "test_key")
        monkeypatch.setattr(_intake, "resolve_and_validate_public_http_url", _test_resolve)
        monkeypatch.setattr(_turbo_mod, "get_http_session", _test_get_session)
        res = await upload_to_turbo_direct(str(sample), api_base=base_url)
        assert res.success is False
        assert res.http_status == 400
        assert "Non-JSON response (HTTP 400)" in res.error
        assert len(res.error) < 300
    finally:
        await runner.cleanup()


@pytest.mark.asyncio
async def test_f27_dump_uuid_prefix_prevents_collision(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    src = tmp_path / "same.mkv"
    src.write_bytes(b"data")
    seen_paths = []

    def fake_copy2(s, d):
        seen_paths.append(d)
        return d

    monkeypatch.setattr(dump_mod.shutil, "copy2", fake_copy2)
    monkeypatch.setattr(conf, "DUMP_CHANNEL", None)
    await dump_mod.dumpdl(str(src), "same.mkv", None, None, None)
    await dump_mod.dumpdl(str(src), "same.mkv", None, None, None)

    assert len(seen_paths) == 2
    assert seen_paths[0] != seen_paths[1]
    assert os.path.basename(seen_paths[0]).endswith("_same.mkv")
    assert os.path.basename(seen_paths[1]).endswith("_same.mkv")


@pytest.mark.asyncio
async def test_f27_tg_gate_decay_throttled_per_quiet_window(monkeypatch):
    gate = tg_gate.TelegramGate(
        min_interval=0.2,
        recovery_quiet_period=10.0,
        jitter=0.0,
    )
    gate._current_interval = 2.0
    gate._flood_count = 3
    gate._last_flood_time = 100.0

    fake_clock = {"t": 115.0}
    monkeypatch.setattr(tg_gate, "time", SimpleNamespace(monotonic=lambda: fake_clock["t"]))
    monkeypatch.setattr(tg_gate.asyncio, "sleep", AsyncMock())
    await gate._acquire_pacing_slot()
    first = gate._current_interval
    assert first == pytest.approx(1.4)
    assert gate._last_flood_time == pytest.approx(115.0)

    # Immediate second call inside quiet window must NOT decay again
    fake_clock["t"] = 116.0
    await gate._acquire_pacing_slot()
    assert gate._current_interval == pytest.approx(first)

    # After another quiet window, decays again
    fake_clock["t"] = 130.0
    await gate._acquire_pacing_slot()
    assert gate._current_interval == pytest.approx(first * 0.7)


@pytest.mark.asyncio
async def test_f27_public_http_does_not_follow_post_redirects(monkeypatch):
    seen = []

    class FakeResp:
        def __init__(self, status, headers=None):
            self.status = status
            self.headers = headers or {}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    class FakeSession:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        def request(self, method, url, allow_redirects=False, **kwargs):
            seen.append((method, url, allow_redirects))
            return FakeResp(307, {"Location": "https://other.example.com/hook"})

    monkeypatch.setattr(public_http, "resolve_and_validate_public_http_url", AsyncMock(side_effect=lambda u, **_: u))
    monkeypatch.setattr(public_http.aiohttp, "TCPConnector", lambda **_: object())
    monkeypatch.setattr(public_http.aiohttp, "ClientSession", FakeSession)

    async with public_http.request("POST", "https://hook.example.com/a", data=b"{}") as resp:
        assert resp.status == 307

    assert seen == [("POST", "https://hook.example.com/a", False)]
