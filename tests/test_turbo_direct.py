"""
Unit tests for TurboViPlay Direct Multipart Web Uploader (100% offline mocks).
Includes Shape A (production), Shape B (nested), and Shape C payloads.
"""

import os
import tempfile
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer

from bot.config import conf
from bot.workers.uploaders.turbo import (
    get_turbo_upload_server,
    upload_to_turbo_direct,
)


@pytest.fixture
def temp_video_file():
    with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as f:
        f.write(b"SAMPLE_VIDEO_DATA_FOR_TURBO" * 100)
        filepath = f.name
    yield filepath
    if os.path.exists(filepath):
        os.remove(filepath)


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
async def test_turbo_upload_server_discovery(start_server):
    app = web.Application()

    async def handle_server(request):
        key = request.query.get("keyApi")
        if key == "valid_key":
            return web.json_response({
                "msg": "OK",
                "server_time": "2026-08-30 12:00:00",
                "status": 200,
                "result": "https://upload-server.turboviplay.com/upload/01",
            })
        return web.json_response({"msg": "Invalid key", "status": 401}, status=401)

    app.router.add_get("/uploadserver", handle_server)
    base_url = await start_server(app)

    server_url = await get_turbo_upload_server(api_key="valid_key", api_base=base_url)
    assert server_url == "https://upload-server.turboviplay.com/upload/01"

    invalid_res = await get_turbo_upload_server(api_key="wrong_key", api_base=base_url)
    assert invalid_res is None


@pytest.mark.asyncio
async def test_turbo_direct_upload_shape_a_production(start_server, temp_video_file):
    """Test Production Shape A: {'videoID': '6a93fbcfa8beb', 'title': '...'} without status/msg."""
    app = web.Application()
    received_data = {}
    upload_attempts = 0

    async def handle_server(request):
        return web.json_response({
            "result": f"https://{request.host}/upload_receiver",
        })

    async def handle_upload(request):
        nonlocal upload_attempts
        upload_attempts += 1
        reader = await request.multipart()
        while True:
            part = await reader.next()
            if part is None:
                break
            if part.name == "keyapi":
                received_data["keyapi"] = await part.text()
            elif part.name == "folder_id":
                received_data["folder_id"] = await part.text()
            elif part.name == "file":
                received_data["filename"] = part.filename
                content = await part.read()
                received_data["content_len"] = len(content)

        # Exact production response shape
        return web.json_response({
            "videoID": "6a93fbcfa8beb",
            "title": "production_sample.mp4",
        })

    app.router.add_get("/uploadserver", handle_server)
    app.router.add_post("/upload_receiver", handle_upload)
    base_url = await start_server(app)

    with patch.object(conf, "TURBO_API_KEY", "test_turbo_key"), \
         patch.object(conf, "TURBO_FOLDER_ID", "folder_99"):

        res = await upload_to_turbo_direct(
            filepath=temp_video_file,
            title="production_sample.mp4",
            api_base=base_url,
        )

        assert res.success is True
        assert res.state == "SUCCESS"
        assert res.video_id == "6a93fbcfa8beb"
        assert res.filecode == "6a93fbcfa8beb"
        assert res.title == "production_sample.mp4"
        assert res.folder_id == "folder_99"

        assert upload_attempts == 1  # No duplicate upload
        assert received_data.get("keyapi") == "test_turbo_key"
        assert received_data.get("folder_id") == "folder_99"
        assert received_data.get("filename") == "production_sample.mp4"
        assert received_data.get("content_len") > 0


@pytest.mark.asyncio
async def test_turbo_direct_upload_shape_b_nested(start_server, temp_video_file):
    """Test Shape B: {'videoID': {'status': 0, 'slug': '...', 'title': '...', 'folder_id': 13}}."""
    app = web.Application()

    async def handle_server(request):
        return web.json_response({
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
            "videoID": {
                "status": 0,
                "slug": "abc123slug",
                "title": "nested_sample.mp4",
                "format": "mp4",
                "folder_id": 13,
            },
            "title": "nested_sample.mp4",
        })

    app.router.add_get("/uploadserver", handle_server)
    app.router.add_post("/upload_receiver", handle_upload)
    base_url = await start_server(app)

    with patch.object(conf, "TURBO_API_KEY", "test_turbo_key"):
        res = await upload_to_turbo_direct(
            filepath=temp_video_file,
            title="nested_sample.mp4",
            api_base=base_url,
        )

        assert res.success is True
        assert res.state == "SUCCESS"
        assert res.video_id == "abc123slug"
        assert res.slug == "abc123slug"
        assert res.title == "nested_sample.mp4"
        assert res.folder_id == "13"


@pytest.mark.asyncio
async def test_turbo_direct_upload_shape_c_legacy(start_server, temp_video_file):
    """Test Shape C: result list format with status: 200 and msg: OK."""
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
            "msg": "OK",
            "status": 200,
            "result": [
                {
                    "filecode": "turbo_abc123",
                    "title": "legacy_sample.mp4",
                    "slug": "turbo-video-slug",
                }
            ],
        })

    app.router.add_get("/uploadserver", handle_server)
    app.router.add_post("/upload_receiver", handle_upload)
    base_url = await start_server(app)

    with patch.object(conf, "TURBO_API_KEY", "test_turbo_key"):
        res = await upload_to_turbo_direct(
            filepath=temp_video_file,
            title="legacy_sample.mp4",
            api_base=base_url,
        )

        assert res.success is True
        assert res.state == "SUCCESS"
        assert res.filecode == "turbo_abc123"
        assert res.video_id == "turbo_abc123"
        assert res.slug == "turbo-video-slug"
        assert res.title == "legacy_sample.mp4"


@pytest.mark.asyncio
async def test_turbo_direct_upload_malformed_200_no_retry(start_server, temp_video_file):
    """Test HTTP 200 with missing videoID: treated as FAILED without blind retry."""
    app = web.Application()
    attempts = 0

    async def handle_server(request):
        return web.json_response({
            "result": f"https://{request.host}/upload_receiver",
        })

    async def handle_upload(request):
        nonlocal attempts
        attempts += 1
        reader = await request.multipart()
        while True:
            part = await reader.next()
            if part is None:
                break
            await part.read()
        return web.json_response({"msg": "Something failed on server", "status": 200})

    app.router.add_get("/uploadserver", handle_server)
    app.router.add_post("/upload_receiver", handle_upload)
    base_url = await start_server(app)

    with patch.object(conf, "TURBO_API_KEY", "test_turbo_key"):
        res = await upload_to_turbo_direct(
            filepath=temp_video_file,
            api_base=base_url,
        )
        assert res.success is False
        assert res.state == "FAILED"
        assert res.retryable is False
        assert attempts == 1  # Did NOT blindly retry


@pytest.mark.asyncio
async def test_turbo_direct_upload_missing_key(temp_video_file):
    with patch.object(conf, "TURBO_API_KEY", None):
        res = await upload_to_turbo_direct(filepath=temp_video_file)
        assert res.success is False
        assert "TURBO_API_KEY is not configured" in res.error


@pytest.mark.asyncio
async def test_turbo_direct_upload_missing_file():
    with patch.object(conf, "TURBO_API_KEY", "valid_key"):
        res = await upload_to_turbo_direct(filepath="non_existent_file_path.mp4")
        assert res.success is False
        assert "Local file not found" in res.error


@pytest.mark.asyncio
async def test_turbo_direct_upload_4xx_rejected(start_server, temp_video_file):
    app = web.Application()

    async def handle_server(request):
        return web.json_response({
            "result": f"https://{request.host}/upload_receiver",
        })

    async def handle_upload(request):
        return web.json_response({"msg": "Forbidden account", "status": 403}, status=403)

    app.router.add_get("/uploadserver", handle_server)
    app.router.add_post("/upload_receiver", handle_upload)
    base_url = await start_server(app)

    with patch.object(conf, "TURBO_API_KEY", "test_turbo_key"):
        res = await upload_to_turbo_direct(
            filepath=temp_video_file,
            api_base=base_url,
        )
        assert res.success is False
        assert res.retryable is False
        assert "403" in res.error


@pytest.mark.asyncio
async def test_turbo_direct_upload_retry_on_5xx(start_server, temp_video_file):
    """Early 500 before the full request body finishes sending remains retryable."""
    import asyncio as _asyncio
    import aiofiles as _aiofiles

    app = web.Application()
    attempts = 0
    early_500_sent = _asyncio.Event()
    orig_open = _aiofiles.open

    def _gated_open(*args, **kwargs):
        ctx = orig_open(*args, **kwargs)
        reads = 0

        class _Gate:
            async def __aenter__(self):
                fh = await ctx.__aenter__()

                class _FH:
                    async def read(self, n=-1):
                        nonlocal reads
                        reads += 1
                        if attempts == 1 and reads == 2:
                            await _asyncio.wait_for(early_500_sent.wait(), timeout=5.0)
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
            "videoID": "retry_success_code",
            "title": "video.mp4",
        })

    app.router.add_get("/uploadserver", handle_server)
    app.router.add_post("/upload_receiver", handle_upload)
    base_url = await start_server(app)

    with patch.object(conf, "TURBO_API_KEY", "test_turbo_key"), \
         patch("bot.workers.uploaders.turbo._CHUNK_SIZE", 512), \
         patch("bot.workers.uploaders.turbo.aiofiles.open", side_effect=_gated_open), \
         patch("asyncio.sleep", new_callable=AsyncMock):
        res = await upload_to_turbo_direct(
            filepath=temp_video_file,
            api_base=base_url,
        )
        assert res.success is True
        assert res.video_id == "retry_success_code"
        assert attempts == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [408, 500, 502, 503, 504])
async def test_turbo_ambiguous_http_after_complete_send_never_retries(
    start_server, temp_video_file, status
):
    app = web.Application()
    attempts = 0

    async def handle_server(request):
        return web.json_response({
            "result": f"https://{request.host}/upload_receiver",
        })

    async def handle_upload(request):
        nonlocal attempts
        attempts += 1
        received = await request.read()
        assert b"SAMPLE_VIDEO_DATA_FOR_TURBO" in received
        return web.Response(text="Upstream Error", status=status)

    app.router.add_get("/uploadserver", handle_server)
    app.router.add_post("/upload_receiver", handle_upload)
    base_url = await start_server(app)

    with patch.object(conf, "TURBO_API_KEY", "test_turbo_key"), \
         patch("asyncio.sleep", new_callable=AsyncMock):
        res = await upload_to_turbo_direct(
            filepath=temp_video_file,
            api_base=base_url,
        )
    assert res.success is False
    assert res.state == "FAILED"
    assert res.retryable is False
    assert res.receipt_unconfirmed is True
    assert res.http_status == status
    assert attempts == 1


@pytest.mark.asyncio
async def test_turbo_429_after_complete_send_still_retries(start_server, temp_video_file):
    app = web.Application()
    attempts = 0

    async def handle_server(request):
        return web.json_response({
            "result": f"https://{request.host}/upload_receiver",
        })

    async def handle_upload(request):
        nonlocal attempts
        attempts += 1
        await request.read()
        if attempts == 1:
            return web.Response(text="Rate limited", status=429, headers={"Retry-After": "1"})
        return web.json_response({"videoID": "turbo_429_ok", "title": "video.mp4"})

    app.router.add_get("/uploadserver", handle_server)
    app.router.add_post("/upload_receiver", handle_upload)
    base_url = await start_server(app)

    with patch.object(conf, "TURBO_API_KEY", "test_turbo_key"), \
         patch("asyncio.sleep", new_callable=AsyncMock) as sleep_mock:
        res = await upload_to_turbo_direct(
            filepath=temp_video_file,
            api_base=base_url,
        )
    assert res.success is True
    assert res.video_id == "turbo_429_ok"
    assert attempts == 2
    sleep_mock.assert_awaited_once_with(1)


async def test_discovery_rejects_oversized_response(start_server):
    app = web.Application()

    async def discover(_request):
        return web.json_response({"url": "https://upload.example/path", "padding": "x" * 65_536})

    app.router.add_get("/uploadserver", discover)
    assert await get_turbo_upload_server("test-key", await start_server(app)) is None


@pytest.mark.parametrize("status", [200, 403])
async def test_turbo_rejection_keeps_server_text_out_of_logs_and_errors(
    monkeypatch, caplog, start_server, temp_video_file, status
):
    app = web.Application()
    key = "fixture-credential-keep-private"

    async def discover(_request):
        return web.json_response({"url": base_url.replace("http:", "https:") + "/upload"})

    async def upload(request):
        await request.read()
        return web.json_response({"msg": key, "keyapi": key}, status=status)

    app.router.add_get("/uploadserver", discover)
    app.router.add_post("/upload", upload)
    base_url = await start_server(app)
    monkeypatch.setattr(conf, "TURBO_API_KEY", key)
    result = await upload_to_turbo_direct(temp_video_file, api_base=base_url)
    assert (result.success, result.retryable, result.http_status) == (False, False, status)
    assert key not in result.error and key not in caplog.text
    assert result.raw_response is None


async def test_dropped_turbo_receipt_never_replays_complete_upload(monkeypatch, start_server, temp_video_file):
    app = web.Application()
    attempts = 0

    async def discover(_request):
        return web.json_response({"url": base_url.replace("http:", "https:") + "/upload"})

    async def upload(request):
        nonlocal attempts
        attempts += 1
        received = await request.read()
        assert b"SAMPLE_VIDEO_DATA_FOR_TURBO" in received
        request.transport.close()
        return web.Response()

    app.router.add_get("/uploadserver", discover)
    app.router.add_post("/upload", upload)
    base_url = await start_server(app)
    monkeypatch.setattr(conf, "TURBO_API_KEY", "fixture-key")
    result = await upload_to_turbo_direct(temp_video_file, api_base=base_url)
    assert (result.state, result.retryable, result.error) == ("FAILED", False, "Upload receipt unavailable")
    assert result.receipt_unconfirmed
    assert attempts == 1
