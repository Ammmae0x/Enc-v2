"""
Explicit safety tests for file handle lifecycle, deterministic closure, fresh handle per retry, and RAM/streaming behavior (offline).
"""

import asyncio
import os
import tempfile
from unittest.mock import AsyncMock, MagicMock, patch

import aiofiles
import aiohttp
import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer

from bot.config import conf
from bot.workers.uploaders.turbo import upload_to_turbo_direct


def _make_tracking_aiofiles_open(handles: list):
    real_aio_open = aiofiles.open

    class _TrackedAsyncFile:
        def __init__(self, *args, **kwargs):
            self._ctx = real_aio_open(*args, **kwargs)
            self._fh = None
            self.closed = False

        async def __aenter__(self):
            self._fh = await self._ctx.__aenter__()
            handles.append(self)
            return self._fh

        async def __aexit__(self, exc_type, exc, tb):
            try:
                return await self._ctx.__aexit__(exc_type, exc, tb)
            finally:
                self.closed = bool(getattr(self._fh, "closed", True))

    return lambda *a, **kw: _TrackedAsyncFile(*a, **kw)


@pytest.fixture
def temp_sample_file():
    with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as f:
        f.write(b"SAMPLE_PAYLOAD_FOR_SAFETY_TEST" * 500)
        path = f.name
    yield path
    if os.path.exists(path):
        os.remove(path)


@pytest_asyncio.fixture
async def start_server():
    servers = []

    async def _run(app):
        server = TestServer(app)
        await server.start_server()
        servers.append(server)
        return f"http://127.0.0.1:{server.port}"

    yield _run

    for s in servers:
        await s.close()


@pytest.fixture(autouse=True)
def _allow_loopback_turbo_server(monkeypatch):
    """Keep turbo.py strict HTTPS + SSRF validation intact while testing against local TestServer."""
    from bot.web import intake
    from bot.workers.uploaders import turbo as turbo_mod

    orig_resolve = intake.resolve_and_validate_public_http_url
    orig_get_session = turbo_mod.get_http_session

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

    monkeypatch.setattr(intake, "resolve_and_validate_public_http_url", _test_resolve)
    monkeypatch.setattr(turbo_mod, "get_http_session", _test_get_session)


@pytest.mark.asyncio
async def test_turbo_file_closed_on_success(start_server, temp_sample_file):
    app = web.Application()

    async def handle_server(request):
        return web.json_response({
            "msg": "OK",
            "status": 200,
            "result": f"https://{request.host}/upload_receiver",
        })

    async def handle_upload(request):
        reader = await request.multipart()
        while True:
            part = await reader.next()
            if part is None:
                break
            await part.read()
        return web.json_response({
            "videoID": "turbo_safe_1",
            "title": "video.mp4",
        })

    app.router.add_get("/uploadserver", handle_server)
    app.router.add_post("/upload_receiver", handle_upload)
    base_url = await start_server(app)

    closed_handles = []

    with patch.object(conf, "TURBO_API_KEY", "key"), \
         patch("bot.workers.uploaders.turbo.aiofiles.open", side_effect=_make_tracking_aiofiles_open(closed_handles)):

        res = await upload_to_turbo_direct(
            filepath=temp_sample_file,
            api_base=base_url,
        )
        assert res.success is True
        assert len(closed_handles) >= 1
        for fh in closed_handles:
            assert fh.closed is True


@pytest.mark.asyncio
async def test_turbo_file_closed_on_4xx(start_server, temp_sample_file):
    app = web.Application()

    async def handle_server(request):
        return web.json_response({
            "result": f"https://{request.host}/upload_receiver",
        })

    async def handle_upload(request):
        return web.json_response({"msg": "Forbidden", "status": 403}, status=403)

    app.router.add_get("/uploadserver", handle_server)
    app.router.add_post("/upload_receiver", handle_upload)
    base_url = await start_server(app)

    closed_handles = []

    with patch.object(conf, "TURBO_API_KEY", "key"), \
         patch("bot.workers.uploaders.turbo.aiofiles.open", side_effect=_make_tracking_aiofiles_open(closed_handles)):

        res = await upload_to_turbo_direct(
            filepath=temp_sample_file,
            api_base=base_url,
        )
        assert res.success is False
        assert len(closed_handles) >= 1
        for fh in closed_handles:
            assert fh.closed is True


@pytest.mark.asyncio
async def test_turbo_file_closed_on_timeout(start_server, temp_sample_file):
    app = web.Application()

    async def handle_server(request):
        return web.json_response({
            "result": f"https://{request.host}/upload_receiver",
        })

    async def handle_upload(request):
        raise aiohttp.ServerTimeoutError("Socket read timeout")

    app.router.add_get("/uploadserver", handle_server)
    app.router.add_post("/upload_receiver", handle_upload)
    base_url = await start_server(app)

    closed_handles = []

    with patch.object(conf, "TURBO_API_KEY", "key"), \
         patch("bot.workers.uploaders.turbo.aiofiles.open", side_effect=_make_tracking_aiofiles_open(closed_handles)), \
         patch("bot.workers.uploaders.turbo._MAX_RETRIES", 1):

        res = await upload_to_turbo_direct(
            filepath=temp_sample_file,
            api_base=base_url,
        )
        assert res.success is False
        assert len(closed_handles) >= 1
        for fh in closed_handles:
            assert fh.closed is True


@pytest.mark.asyncio
async def test_turbo_fresh_file_handle_per_retry(start_server, temp_sample_file):
    app = web.Application()
    attempts = 0
    early_500_sent = asyncio.Event()
    opened_handles = []
    tracking_open = _make_tracking_aiofiles_open(opened_handles)

    def _gated_tracking_open(*args, **kwargs):
        ctx = tracking_open(*args, **kwargs)
        reads = 0

        class _Gate:
            async def __aenter__(self):
                fh = await ctx.__aenter__()

                class _FH:
                    async def read(self, n=-1):
                        nonlocal reads
                        reads += 1
                        if attempts == 1 and reads == 2:
                            await asyncio.wait_for(early_500_sent.wait(), timeout=5.0)
                        return await fh.read(n)

                return _FH()

            async def __aexit__(self, *a):
                return await ctx.__aexit__(*a)

        return _Gate()

    async def handle_server(request):
        return web.json_response({
            "result": f"https://{request.host}/upload_receiver",
        })

    async def handle_upload(request):
        nonlocal attempts
        attempts += 1
        if attempts < 2:
            early_500_sent.set()
            return web.Response(text="Server Error", status=500)
        await request.read()
        return web.json_response({
            "videoID": "turbo_retry_code",
            "title": "video.mp4",
        })

    app.router.add_get("/uploadserver", handle_server)
    app.router.add_post("/upload_receiver", handle_upload)
    base_url = await start_server(app)

    with patch.object(conf, "TURBO_API_KEY", "key"), \
         patch("bot.workers.uploaders.turbo._CHUNK_SIZE", 512), \
         patch("bot.workers.uploaders.turbo.aiofiles.open", side_effect=_gated_tracking_open), \
         patch("asyncio.sleep", new_callable=AsyncMock):

        res = await upload_to_turbo_direct(
            filepath=temp_sample_file,
            api_base=base_url,
        )

        assert res.success is True
        assert attempts == 2
        # Exactly 2 fresh aiofiles handles opened (one for attempt 1, one for attempt 2)
        assert len(opened_handles) == 2
        assert opened_handles[0] != opened_handles[1]
        # Both file handles are deterministically closed
        assert opened_handles[0].closed is True
        assert opened_handles[1].closed is True


# ============================================================================
# Telegram Upload Failure Reporting Safety Tests (ConnectionResetError)
# ============================================================================

@pytest.mark.asyncio
async def test_dumpdl_failed_upload_never_reports_success():
    """Verify dumpdl edits message with failure and never reports success when upload returns None."""
    from bot.workers.uploaders.dump import dumpdl

    mock_msg = AsyncMock()
    mock_reply = AsyncMock()
    mock_reply.chat.id = 123
    mock_reply.id = 456
    mock_reply.edit = AsyncMock()
    mock_msg.reply = AsyncMock(return_value=mock_reply)

    async def fake_exec(func, *args, **kwargs):
        if callable(func):
            res = func(*args, **kwargs)
            if asyncio.iscoroutine(res):
                return await res
            return res
        return mock_reply

    with patch("bot.workers.uploaders.dump.shutil.copy2"), \
         patch("bot.workers.uploaders.dump.Path") as mock_path_cls, \
         patch("bot.workers.uploaders.dump.uploader") as mock_uploader_cls, \
         patch("bot.workers.uploaders.dump.s_remove"), \
         patch("bot.workers.uploaders.dump.asyncio.sleep", new_callable=AsyncMock), \
         patch("bot.workers.uploaders.dump.tg_gate.execute", side_effect=fake_exec):

        mock_stat = MagicMock()
        mock_stat.st_size = 1000
        mock_path_inst = MagicMock()
        mock_path_inst.stat.return_value = mock_stat
        mock_path_cls.return_value = mock_path_inst

        # Telegram upload fails with ConnectionResetError, returning None
        mock_up_inst = MagicMock()
        mock_up_inst.is_cancelled = False
        mock_up_inst.upload_error = "ConnectionResetError: peer reset"
        mock_up_inst.start = AsyncMock(return_value=None)
        mock_uploader_cls.return_value = mock_up_inst

        await dumpdl("test.mp4", "test.mp4", "thumb.jpg", 123, mock_msg)

        # Must have edited reply with failure
        mock_reply.edit.assert_called_once()
        edit_text = mock_reply.edit.call_args[0][0]
        assert "dump failed" in edit_text
        assert "dumped successfully" not in edit_text
