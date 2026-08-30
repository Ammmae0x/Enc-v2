"""
Unit tests for TurboViPlay Direct Multipart Web Uploader (100% offline mocks).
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
from bot.workers.uploaders.turbo import (
    get_turbo_upload_server,
    upload_to_turbo_direct,
    TurboUploadResult,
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
async def test_turbo_direct_upload_success(start_server, temp_video_file):
    app = web.Application()
    received_data = {}

    async def handle_server(request):
        # Dynamically use the incoming host:port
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
            if part.name == "keyapi":
                received_data["keyapi"] = await part.text()
            elif part.name == "folder_id":
                received_data["folder_id"] = await part.text()
            elif part.name == "file":
                received_data["filename"] = part.filename
                content = await part.read()
                received_data["content_len"] = len(content)

        return web.json_response({
            "msg": "OK",
            "status": 200,
            "result": [
                {
                    "filecode": "turbo_abc123",
                    "title": "custom_sample.mp4",
                    "slug": "turbo-video-slug",
                }
            ],
        })

    app.router.add_get("/uploadserver", handle_server)
    app.router.add_post("/upload_receiver", handle_upload)
    base_url = await start_server(app)

    with patch.object(conf, "TURBO_API_KEY", "test_turbo_key"), \
         patch.object(conf, "TURBO_FOLDER_ID", "folder_99"):

        res = await upload_to_turbo_direct(
            filepath=temp_video_file,
            title="custom_sample.mp4",
            api_base=base_url,
        )

        assert res.success is True
        assert res.state == "SUCCESS"
        assert res.filecode == "turbo_abc123"
        assert res.video_id == "turbo_abc123"
        assert res.slug == "turbo-video-slug"
        assert res.title == "custom_sample.mp4"

        assert received_data.get("keyapi") == "test_turbo_key"
        assert received_data.get("folder_id") == "folder_99"
        assert received_data.get("filename") == "custom_sample.mp4"
        assert received_data.get("content_len") > 0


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
            "msg": "OK",
            "status": 200,
            "result": f"http://{request.host}/upload_receiver",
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
    app = web.Application()
    attempts = 0

    async def handle_server(request):
        return web.json_response({
            "msg": "OK",
            "status": 200,
            "result": f"http://{request.host}/upload_receiver",
        })

    async def handle_upload(request):
        nonlocal attempts
        attempts += 1
        if attempts < 2:
            return web.Response(text="Server Error", status=500)
        return web.json_response({
            "msg": "OK",
            "status": 200,
            "result": [{"filecode": "retry_success_code", "title": "video.mp4"}],
        })

    app.router.add_get("/uploadserver", handle_server)
    app.router.add_post("/upload_receiver", handle_upload)
    base_url = await start_server(app)

    with patch.object(conf, "TURBO_API_KEY", "test_turbo_key"), \
         patch("asyncio.sleep", new_callable=AsyncMock):
        res = await upload_to_turbo_direct(
            filepath=temp_video_file,
            api_base=base_url,
        )
        assert res.success is True
        assert res.filecode == "retry_success_code"
        assert attempts == 2
