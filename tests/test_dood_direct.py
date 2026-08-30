"""
Unit tests for DoodStream Direct Multipart Local Uploader (100% offline mocks).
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
from bot.workers.uploaders.dood import (
    get_dood_upload_server,
    upload_to_dood_direct,
    DoodUploadResult,
)


@pytest.fixture
def temp_video_file():
    with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as f:
        f.write(b"SAMPLE_VIDEO_DATA_FOR_DOOD" * 100)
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
async def test_dood_upload_server_discovery(start_server):
    app = web.Application()

    async def handle_server(request):
        key = request.query.get("key")
        if key == "valid_dood_key":
            return web.json_response({
                "msg": "OK",
                "server_time": "2026-08-30 12:00:00",
                "status": 200,
                "result": "https://upload.doodapi.co/upload/01?token=123",
            })
        return web.json_response({"msg": "Invalid key", "status": 401}, status=401)

    app.router.add_get("/api/upload/server", handle_server)
    base_url = await start_server(app)

    server_url = await get_dood_upload_server(api_key="valid_dood_key", api_base=base_url)
    assert server_url == "https://upload.doodapi.co/upload/01?token=123"

    invalid_res = await get_dood_upload_server(api_key="wrong_key", api_base=base_url)
    assert invalid_res is None


@pytest.mark.asyncio
async def test_dood_direct_upload_success(start_server, temp_video_file):
    app = web.Application()
    received_data = {}

    async def handle_server(request):
        return web.json_response({
            "msg": "OK",
            "status": 200,
            "result": f"http://{request.host}/dood_receiver",
        })

    async def handle_upload(request):
        reader = await request.multipart()
        while True:
            part = await reader.next()
            if part is None:
                break
            if part.name == "api_key":
                received_data["api_key"] = await part.text()
            elif part.name == "fld_id":
                received_data["fld_id"] = await part.text()
            elif part.name == "file":
                received_data["filename"] = part.filename
                content = await part.read()
                received_data["content_len"] = len(content)

        return web.json_response({
            "msg": "OK",
            "status": 200,
            "result": [
                {
                    "filecode": "dood_xyz789",
                    "download_url": "https://dood.to/d/dood_xyz789",
                    "title": "dood_custom_name.mp4",
                }
            ],
        })

    app.router.add_get("/api/upload/server", handle_server)
    app.router.add_post("/dood_receiver", handle_upload)
    base_url = await start_server(app)

    with patch.object(conf, "DOOD_API_KEY", "test_dood_key"), \
         patch.object(conf, "DOOD_FOLDER_ID", "folder_88"):

        res = await upload_to_dood_direct(
            filepath=temp_video_file,
            title="dood_custom_name.mp4",
            api_base=base_url,
        )

        assert res.success is True
        assert res.state == "SUCCESS"
        assert res.filecode == "dood_xyz789"
        assert res.download_url == "https://dood.to/d/dood_xyz789"
        assert res.title == "dood_custom_name.mp4"

        assert received_data.get("api_key") == "test_dood_key"
        assert received_data.get("fld_id") == "folder_88"
        assert received_data.get("filename") == "dood_custom_name.mp4"
        assert received_data.get("content_len") > 0


@pytest.mark.asyncio
async def test_dood_direct_upload_missing_key(temp_video_file):
    with patch.object(conf, "DOOD_API_KEY", None):
        res = await upload_to_dood_direct(filepath=temp_video_file)
        assert res.success is False
        assert "DOOD_API_KEY is not configured" in res.error


@pytest.mark.asyncio
async def test_dood_direct_upload_missing_file():
    with patch.object(conf, "DOOD_API_KEY", "valid_key"):
        res = await upload_to_dood_direct(filepath="non_existent_file_path.mp4")
        assert res.success is False
        assert "Local file not found" in res.error


@pytest.mark.asyncio
async def test_dood_direct_upload_4xx_rejected(start_server, temp_video_file):
    app = web.Application()

    async def handle_server(request):
        return web.json_response({
            "msg": "OK",
            "status": 200,
            "result": f"http://{request.host}/dood_receiver",
        })

    async def handle_upload(request):
        return web.json_response({"msg": "Unauthorized", "status": 401}, status=401)

    app.router.add_get("/api/upload/server", handle_server)
    app.router.add_post("/dood_receiver", handle_upload)
    base_url = await start_server(app)

    with patch.object(conf, "DOOD_API_KEY", "test_dood_key"):
        res = await upload_to_dood_direct(
            filepath=temp_video_file,
            api_base=base_url,
        )
        assert res.success is False
        assert res.retryable is False
        assert "401" in res.error


@pytest.mark.asyncio
async def test_dood_direct_upload_retry_on_5xx(start_server, temp_video_file):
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
            return web.Response(text="Bad Gateway", status=502)
        return web.json_response({
            "msg": "OK",
            "status": 200,
            "result": [{"filecode": "dood_retry_success", "title": "video.mp4"}],
        })

    app.router.add_get("/api/upload/server", handle_server)
    app.router.add_post("/dood_receiver", handle_upload)
    base_url = await start_server(app)

    with patch.object(conf, "DOOD_API_KEY", "test_dood_key"), \
         patch("asyncio.sleep", new_callable=AsyncMock):
        res = await upload_to_dood_direct(
            filepath=temp_video_file,
            api_base=base_url,
        )
        assert res.success is True
        assert res.filecode == "dood_retry_success"
        assert attempts == 2
