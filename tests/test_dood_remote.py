"""
Tests for DoodStream Remote Uploader and Status Monitoring with mock HTTP server.
"""

import pytest
from aiohttp import web
from bot.config import conf
from bot.workers.uploaders.dood import (
    upload_to_dood_remote,
    check_dood_status,
    monitor_dood_upload,
    DoodUploadResult,
)


@pytest.mark.asyncio
async def test_dood_remote_accepted(aiohttp_server):
    conf.DOOD_API_KEY = "test_dood_key"
    conf.DOOD_FOLDER_ID = "fld_999"

    async def mock_upload_url(request: web.Request):
        assert request.query.get("key") == "test_dood_key"
        assert request.query.get("url") == "https://gateway.example.com/media/abc/video.mp4"
        assert request.query.get("fld_id") == "fld_999"
        assert request.query.get("new_title") == "Dood Anime Ep 1"

        return web.json_response({
            "msg": "OK",
            "server_time": "2026-08-30 12:00:00",
            "status": 200,
            "result": {
                "filecode": "dood12345",
                "download_url": "https://dood.to/d/dood12345",
            },
        })

    app = web.Application()
    app.router.add_get("/api/upload/url", mock_upload_url)
    server = await aiohttp_server(app)

    res: DoodUploadResult = await upload_to_dood_remote(
        media_url="https://gateway.example.com/media/abc/video.mp4",
        title="Dood Anime Ep 1",
        api_base=str(server.make_url("")),
    )

    assert res.success is True
    assert res.state == "REMOTE_ACCEPTED"
    assert res.filecode == "dood12345"
    assert res.download_url == "https://dood.to/d/dood12345"


@pytest.mark.asyncio
async def test_dood_monitoring_success(aiohttp_server):
    conf.DOOD_API_KEY = "test_dood_key"

    calls = 0

    async def mock_status(request: web.Request):
        nonlocal calls
        calls += 1
        assert request.query.get("key") == "test_dood_key"
        assert request.query.get("file_code") == "dood12345"

        if calls == 1:
            return web.json_response({
                "msg": "OK",
                "status": 200,
                "result": {
                    "status": "working",
                    "bytes_loaded": 5000,
                    "total_size": 10000,
                },
            })
        else:
            return web.json_response({
                "msg": "OK",
                "status": 200,
                "result": {
                    "status": "complete",
                    "bytes_loaded": 10000,
                    "total_size": 10000,
                },
            })

    app = web.Application()
    app.router.add_get("/api/urlupload/status", mock_status)
    server = await aiohttp_server(app)

    res = await monitor_dood_upload(
        filecode="dood12345",
        poll_interval=0.1,
        timeout_seconds=5,
        api_base=str(server.make_url("")),
    )

    assert res.success is True
    assert res.state == "SUCCESS"
    assert res.filecode == "dood12345"
    assert calls == 2


@pytest.mark.asyncio
async def test_dood_monitoring_failed(aiohttp_server):
    conf.DOOD_API_KEY = "test_dood_key"

    async def mock_status(request: web.Request):
        return web.json_response({
            "msg": "OK",
            "status": 200,
            "result": {
                "status": "error",
                "bytes_loaded": 0,
                "total_size": 0,
            },
        })

    app = web.Application()
    app.router.add_get("/api/urlupload/status", mock_status)
    server = await aiohttp_server(app)

    res = await monitor_dood_upload(
        filecode="dood_err",
        poll_interval=0.1,
        timeout_seconds=5,
        api_base=str(server.make_url("")),
    )

    assert res.success is False
    assert res.state == "FAILED"
    assert res.filecode == "dood_err"
