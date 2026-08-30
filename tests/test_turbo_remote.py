"""
Tests for TurboViPlay Remote Uploader with mock HTTP server.
"""

import pytest
from aiohttp import web
from bot.config import conf
from bot.workers.uploaders.turbo import upload_to_turbo_remote, TurboUploadResult


@pytest.mark.asyncio
async def test_turbo_remote_accepted(aiohttp_server):
    conf.TURBO_API_KEY = "test_turbo_key"
    conf.TURBO_FOLDER_NAME = "anime_folder"

    async def mock_upload_url(request: web.Request):
        assert request.query.get("keyApi") == "test_turbo_key"
        assert request.query.get("url") == "https://gateway.example.com/media/abc/video.mp4"
        assert request.query.get("nameFolder") == "anime_folder"
        assert request.query.get("newTitle") == "Test Anime Ep 1"

        return web.json_response({
            "msg": "OK",
            "server_time": "2026-08-30 12:00:00",
            "status": 200,
            "total_slots": "10",
            "used_slots": "1",
        })

    app = web.Application()
    app.router.add_get("/uploadUrl", mock_upload_url)
    server = await aiohttp_server(app)

    res: TurboUploadResult = await upload_to_turbo_remote(
        media_url="https://gateway.example.com/media/abc/video.mp4",
        title="Test Anime Ep 1",
        api_base=str(server.make_url("")),
    )

    assert res.success is True
    assert res.state == "REMOTE_ACCEPTED"
    assert res.total_slots == "10"
    assert res.used_slots == "1"
    assert res.title == "Test Anime Ep 1"


@pytest.mark.asyncio
async def test_turbo_remote_rejected_4xx(aiohttp_server):
    conf.TURBO_API_KEY = "invalid_key"

    async def mock_upload_url(request: web.Request):
        return web.json_response({"msg": "Invalid API Key", "status": 401}, status=401)

    app = web.Application()
    app.router.add_get("/uploadUrl", mock_upload_url)
    server = await aiohttp_server(app)

    res: TurboUploadResult = await upload_to_turbo_remote(
        media_url="https://gateway.example.com/media/abc/video.mp4",
        api_base=str(server.make_url("")),
    )

    assert res.success is False
    assert res.state == "FAILED"
    assert res.retryable is False
    assert "Invalid API Key" in res.error or "401" in res.error


@pytest.mark.asyncio
async def test_turbo_remote_missing_key():
    conf.TURBO_API_KEY = None
    res: TurboUploadResult = await upload_to_turbo_remote(
        media_url="https://gateway.example.com/media/abc/video.mp4"
    )
    assert res.success is False
    assert "TURBO_API_KEY is not configured" in res.error
