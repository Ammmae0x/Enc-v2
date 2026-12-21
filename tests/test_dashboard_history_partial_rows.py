"""An older malformed row must not make the dashboard History tab fail."""
from aiohttp.test_utils import TestClient, TestServer

from bot.config import _bot
from bot.web.server import create_app


async def test_dashboard_history_keeps_valid_rows_and_filter_facets(monkeypatch):
    record = {
        "name": "Movie.mkv", "timestamp": 1_700_000_000.0,
        "input_bytes": 100, "output_bytes": 75,
        "preset": "standard", "category": "movie", "codec": "hevc",
    }
    history = {"records": [None, record, "old placeholder"]}
    monkeypatch.setattr(_bot, "encode_history", history)
    async with TestClient(TestServer(create_app("dashboard-test"))) as client:
        response = await client.get("/api/history", headers={"Authorization": "Bearer dashboard-test"})
        assert response.status == 200
        body = await response.json()

    assert body["total"] == 1 and body["items"][0]["name"] == "Movie.mkv"
    assert body["facets"] == {"presets": ["standard"], "categories": ["movie"], "codecs": ["hevc"]}
    assert history["records"] == [None, record, "old placeholder"]
