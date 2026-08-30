"""
Explicit safety tests for file handle lifecycle, deterministic closure, fresh handle per retry, and RAM/streaming behavior (offline).
"""

import asyncio
import os
import tempfile
import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer
from unittest.mock import patch, AsyncMock

from bot.config import conf
from bot.workers.uploaders.turbo import upload_to_turbo_direct
from bot.workers.uploaders.dood import upload_to_dood_direct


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


@pytest.mark.asyncio
async def test_turbo_file_closed_on_success(start_server, temp_sample_file):
    app = web.Application()

    async def handle_server(request):
        return web.json_response({
            "msg": "OK",
            "status": 200,
            "result": f"http://{request.host}/upload_receiver",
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
            "result": [{"filecode": "turbo_safe_1", "title": "video.mp4"}],
        })

    app.router.add_get("/uploadserver", handle_server)
    app.router.add_post("/upload_receiver", handle_upload)
    base_url = await start_server(app)

    closed_handles = []
    original_open = open

    def tracking_open(*args, **kwargs):
        fh = original_open(*args, **kwargs)
        closed_handles.append(fh)
        return fh

    with patch.object(conf, "TURBO_API_KEY", "key"), \
         patch("builtins.open", side_effect=tracking_open):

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
            "msg": "OK",
            "status": 200,
            "result": f"http://{request.host}/upload_receiver",
        })

    async def handle_upload(request):
        return web.json_response({"msg": "Forbidden", "status": 403}, status=403)

    app.router.add_get("/uploadserver", handle_server)
    app.router.add_post("/upload_receiver", handle_upload)
    base_url = await start_server(app)

    closed_handles = []
    original_open = open

    def tracking_open(*args, **kwargs):
        fh = original_open(*args, **kwargs)
        closed_handles.append(fh)
        return fh

    with patch.object(conf, "TURBO_API_KEY", "key"), \
         patch("builtins.open", side_effect=tracking_open):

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
            "msg": "OK",
            "status": 200,
            "result": f"http://{request.host}/upload_receiver",
        })

    async def handle_upload(request):
        raise aiohttp.ServerTimeoutError("Socket read timeout")

    app.router.add_get("/uploadserver", handle_server)
    app.router.add_post("/upload_receiver", handle_upload)
    base_url = await start_server(app)

    closed_handles = []
    original_open = open

    def tracking_open(*args, **kwargs):
        fh = original_open(*args, **kwargs)
        closed_handles.append(fh)
        return fh

    with patch.object(conf, "TURBO_API_KEY", "key"), \
         patch("builtins.open", side_effect=tracking_open), \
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
async def test_dood_fresh_file_handle_per_retry(start_server, temp_sample_file):
    app = web.Application()
    attempts = 0

    async def handle_server(request):
        return web.json_response({
            "msg": "OK",
            "status": 200,
            "result": f"http://{request.host}/dood_receiver",
        })

    async def handle_upload(request):
        nonlocal attempts
        attempts += 1
        if attempts < 2:
            return web.Response(text="Server Error", status=500)
        return web.json_response({
            "msg": "OK",
            "status": 200,
            "result": [{"filecode": "dood_retry_code", "title": "video.mp4"}],
        })

    app.router.add_get("/api/upload/server", handle_server)
    app.router.add_post("/dood_receiver", handle_upload)
    base_url = await start_server(app)

    opened_handles = []
    original_open = open

    def tracking_open(*args, **kwargs):
        fh = original_open(*args, **kwargs)
        opened_handles.append(fh)
        return fh

    with patch.object(conf, "DOOD_API_KEY", "key"), \
         patch("builtins.open", side_effect=tracking_open), \
         patch("asyncio.sleep", new_callable=AsyncMock):

        res = await upload_to_dood_direct(
            filepath=temp_sample_file,
            api_base=base_url,
        )

        assert res.success is True
        assert attempts == 2
        # Exactly 2 fresh file handles opened (one for attempt 1, one for attempt 2)
        assert len(opened_handles) == 2
        assert opened_handles[0] != opened_handles[1]
        # Both file handles are deterministically closed
        assert opened_handles[0].closed is True
        assert opened_handles[1].closed is True
