"""Invalid historical timestamps cannot break the owner-only failure dashboards."""
import copy
import json

import pytest
from aiohttp.test_utils import TestClient, TestServer

from bot.config import _bot
from bot.utils import quarantine_utils
from bot.web import ops
from bot.web.server import create_app

AUTH = {"Authorization": "Bearer dashboard-test"}


def _record(number, timestamp):
    name = f"neutral-{number}.mkv"
    return {
        "queue_id": [-100, number], "queue_id_is_tuple": True,
        "name": name, "reason": "Authentication required (HTTP 401)",
        "err_type": "DOWNLOAD", "category": "AUTH_OR_POLICY", "is_transient": False,
        "timestamp": timestamp,
        "job_entry": [name, [1, None], ["v", "f", ["yt-dlp", "None"], None,
                      [True, f"https://media.example/video/{number}"]]],
        "queue_meta": {"priority": 1},
    }


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -1, 10 ** 400, True, "invalid"])
async def test_failure_endpoints_preserve_all_rows_and_strict_json(monkeypatch, bad):
    healthy, damaged = _record(1, 1700000000.25), _record(2, bad)
    held = {quarantine_utils.key(tuple(r["queue_id"])): {"count": 2, "held": True, "record": r}
            for r in (healthy, damaged)}
    monkeypatch.setattr(_bot, "quarantine", held)
    monkeypatch.setattr(_bot, "failed_jobs", [_record(3, bad)])
    monkeypatch.setattr(_bot, "queue", {})
    monkeypatch.setattr(_bot, "queue_meta", {})
    original = copy.deepcopy(held)
    async with TestClient(TestServer(create_app("dashboard-test"))) as client:
        response = await client.get("/api/settings/source-sessions", headers=AUTH)
        assert response.status == 200
        payload = await response.json()
        rows = {r["name"]: r for r in payload["blocked_jobs"]}
        assert set(rows) == {"neutral-1.mkv", "neutral-2.mkv", "neutral-3.mkv"}
        assert rows["neutral-1.mkv"]["timestamp"] == 1700000000
        assert rows["neutral-2.mkv"]["timestamp"] is None
        assert rows["neutral-3.mkv"]["timestamp"] is None
        response = await client.get("/api/quarantine", headers=AUTH)
        assert response.status == 200
        payload = await response.json()
        json.dumps(payload, allow_nan=False)
        rows = {r["name"]: r for r in payload["items"]}
        assert rows["neutral-1.mkv"]["timestamp"] == 1700000000.25
        assert rows["neutral-2.mkv"]["timestamp"] is None
        response = await client.get("/api/ops", headers=AUTH)
        assert response.status == 200
        payload = await response.json()
        assert payload["recent_failures"][0]["timestamp"] is None
        json.dumps(payload["recent_failures"], allow_nan=False)
    assert held == original  # reads cannot mutate recoverable records


@pytest.mark.parametrize("timestamp, legacy, expected", [
    (0, 1700000000, 0.0),
    (None, 1700000000.5, 1700000000.5),
    (None, "2023-11-14T22:13:20+00:00", "2023-11-14T22:13:20+00:00"),
    (None, float("nan"), None),
    (None, "invalid", None),
])
def test_quarantine_legacy_timestamp_projection(monkeypatch, timestamp, legacy, expected):
    row = _record(1, timestamp)
    row["failed_at"] = legacy
    monkeypatch.setattr(quarantine_utils, "held_rows", lambda: {"id": {"count": 2, "record": row}})
    result = ops.quarantine_snapshot()["items"][0]
    assert result["timestamp"] == expected
    json.dumps(result, allow_nan=False)
