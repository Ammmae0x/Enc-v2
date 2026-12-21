"""Old measurements should not break the browser's queue response."""

import json

from aiohttp.test_utils import TestClient, TestServer

from bot.config import _bot
from bot.web.server import create_app


def _invalid_json_number(value):
    raise ValueError(f"Non-JSON number: {value}")


async def test_dashboard_queue_projections_keep_only_available_numeric_metrics(monkeypatch):
    old, known = (1, 1), (1, 2)
    monkeypatch.setattr(_bot, "queue", {old: ["Archive.mkv"], known: ["Known.mkv"]})
    monkeypatch.setattr(_bot, "queue_meta", {
        old: {"size_bytes": float("inf"), "media_seconds": float("nan"), "height": "N/A"},
        known: {"size_bytes": "1024", "media_seconds": "12.5", "height": "1080"},
    })
    async with TestClient(TestServer(create_app("dashboard-test"))) as client:
        response = await client.get("/api/queue", headers={"Authorization": "Bearer dashboard-test"})
        assert response.status == 200
        body = json.loads(await response.text(), parse_constant=_invalid_json_number)
    before, after = body["items"]
    fields = ("size_bytes", "media_seconds", "height")
    assert before["name"] == "Archive.mkv"
    assert [before[key] for key in fields] == [None, None, None]
    assert [after[key] for key in fields] == [1024, 12.5, 1080]
