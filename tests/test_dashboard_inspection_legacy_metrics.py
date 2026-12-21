"""Inspecting a queued job works before the original file can be probed."""

import json

from aiohttp.test_utils import TestClient, TestServer

from bot.config import _bot
from bot.web.api import identity
from bot.web.server import create_app


async def test_inspecting_an_undownloaded_job_tolerates_legacy_measurements(monkeypatch):
    qid = (1, 2)
    name = "legacy_job_without_download.mkv"
    monkeypatch.setattr(_bot, "queue", {qid: [name]})
    monkeypatch.setattr(_bot, "queue_meta", {qid: {
        "height": "N/A", "width": "1920", "size_bytes": "4096", "fps": float("nan"),
        "media_seconds": "Infinity", "bit_depth": "", "bitrate_kbps": "unknown",
    }})
    async with TestClient(TestServer(create_app("dashboard-test"))) as client:
        response = await client.get(
            f"/api/queue/inspect?id={identity(qid)}",
            headers={"Authorization": "Bearer dashboard-test"},
        )
        assert response.status == 200
        data = await response.json()
    json.dumps(data, allow_nan=False)
    report = data["inspection"]
    assert data["probed"] is False
    assert report["video"]["resolution"] == "pending probe"
    assert report["video"]["width"] == 1920
    assert report["size_bytes"] == 4096
    assert report["duration"] == report["video"]["fps"] == 0
