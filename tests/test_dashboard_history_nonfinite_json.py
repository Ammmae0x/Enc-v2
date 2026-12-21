"""Undefined legacy measurements must be representable in browser JSON."""
import json

from aiohttp.test_utils import TestClient, TestServer

from bot.config import _bot
from bot.web.server import create_app


def reject_json_constant(value):
    raise ValueError(f"Non-JSON numeric token: {value}")


async def test_dashboard_history_projects_nonfinite_metrics_as_null(monkeypatch):
    row = {
        "name": "Movie.mkv", "timestamp": 1_700_000_000.0,
        "input_bytes": float("inf"), "output_bytes": 75,
        "ssim": float("nan"), "psnr": float("inf"), "encode_seconds": float("-inf"),
    }
    monkeypatch.setattr(_bot, "encode_history", {"records": [row]})
    async with TestClient(TestServer(create_app("dashboard-test"))) as client:
        response = await client.get("/api/history", headers={"Authorization": "Bearer dashboard-test"})
        assert response.status == 200
        body = json.loads(await response.text(), parse_constant=reject_json_constant)

    visible = body["items"][0]
    assert visible["name"] == "Movie.mkv" and visible["output_bytes"] == 75
    assert all(visible[k] is None for k in ("input_bytes", "ssim", "psnr", "encode_seconds"))
    assert body["summary"]["total_input_bytes"] == 0
