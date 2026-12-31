"""Large queue polling avoids resending or rendering unchanged queue snapshots."""

import hashlib
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from aiohttp.test_utils import TestClient, TestServer

from bot.config import _bot
from bot.web import api
from bot.web.server import create_app


@pytest.mark.parametrize("payload", [
    {},
    {"revision": 1, "items": []},
    {"revision": 2, "items": [{"name": "Fixture \"雪\".mkv", "ladder": [720, 480]}]},
])
def test_queue_preencoded_response_preserves_exact_serialization(payload):
    encoded = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    token = hashlib.sha256(encoded).hexdigest()
    result = api._queue_conditional_payload(payload, None)
    expected = {**payload, "snapshot_token": token}
    assert result == expected
    assert type(result.serialized_bytes) is bytes
    assert result.serialized_bytes == json.dumps(
        expected, separators=(",", ":")
    ).encode("utf-8")
    unchanged = api._queue_conditional_payload(payload, token)
    assert unchanged.serialized_bytes == json.dumps(
        {"unchanged": True, "snapshot_token": token}, separators=(",", ":")
    ).encode("utf-8")


@pytest.mark.asyncio
async def test_large_queue_conditional_poll_is_small_and_refreshes_live_changes(
    monkeypatch,
):
    qids = [(1, i + 1) for i in range(925)]
    _bot.queue.update(
        {
            qid: [f"Fixture episode {i:04d}.mkv", (1, None), []]
            for i, qid in enumerate(qids)
        }
    )
    _bot.queue_meta.update(
        {qid: {"priority": 1, "size_bytes": 10000000 + i} for i, qid in enumerate(qids)}
    )
    cached = {}
    presets = ["hevc", "h264"]
    monkeypatch.setattr(api, "list_preset_names", lambda: list(presets))
    monkeypatch.setattr(api, "dashboard_ready_sizes", lambda: dict(cached))
    monkeypatch.setattr(api.job_control, "active", None)

    params = {"page_size": 250}
    full = await api.snapshot("/api/queue", params)
    assert len(full["items"]) == 250 and full["total"] == 925
    token = full["snapshot_token"]
    same = await api.snapshot("/api/queue", {**params, "since": token})
    assert same == {"unchanged": True, "snapshot_token": token}
    assert len(json.dumps(same)) * 500 < len(json.dumps(full))
    assert (await api.snapshot("/api/queue", {**params, "since": "unrecognized"}))[
        "items"
    ] == full["items"]

    # Stage and prefetch receipt changes can occur without a queue revision.
    monkeypatch.setattr(
        api.job_control,
        "active",
        SimpleNamespace(job=SimpleNamespace(queue_id=qids[0]), stage="encode"),
    )
    active = await api.snapshot("/api/queue", {**params, "since": token})
    assert active["revision"] == full["revision"]
    assert active["snapshot_token"] != token
    assert active["items"][0]["stage"] == "encode"
    cached[qids[20]] = 999999
    changed = await api.snapshot("/api/queue", {**params, "since": active["snapshot_token"]})
    assert changed["items"][20]["cached_bytes"] == 999999
    assert changed["snapshot_token"] != active["snapshot_token"]
    # Catalog changes and revisioned metadata updates invalidate the page.
    presets.append("av1")
    updated = await api.snapshot("/api/queue", {**params, "since": changed["snapshot_token"]})
    assert updated["presets"] == ["hevc", "h264", "av1"]
    _bot.queue_meta[qids[20]]["priority"] = 3
    api.bump_queue_version()
    meta = await api.snapshot("/api/queue", {**params, "since": updated["snapshot_token"]})
    assert meta["items"][20]["priority"] == 3
    assert meta["snapshot_token"] != updated["snapshot_token"]


@pytest.mark.asyncio
async def test_queue_conditional_http_response_saves_large_payload(monkeypatch):
    qids = [(1, i + 1) for i in range(925)]
    _bot.queue.update(
        {
            qid: [f"Fixture episode {i:04d}.mkv", (1, None), []]
            for i, qid in enumerate(qids)
        }
    )
    monkeypatch.setattr(api, "list_preset_names", lambda: ["hevc"])
    monkeypatch.setattr(api, "dashboard_ready_sizes", lambda: {})
    async with TestClient(TestServer(create_app("fixture-dashboard-token"))) as client:
        auth = {"Authorization": "Bearer fixture-dashboard-token"}
        params = {"page_size": "250"}
        first = await client.get("/api/queue", params=params, headers=auth)
        body = await first.read()
        assert first.status == 200
        token = json.loads(body)["snapshot_token"]
        unchanged = await client.get(
            "/api/queue", params={**params, "since": token}, headers=auth
        )
        small = await unchanged.read()
        assert unchanged.status == 200
        assert json.loads(small) == {"unchanged": True, "snapshot_token": token}
        assert len(small) * 500 < len(body)
        again = await client.get("/api/queue", headers=auth)
        page = await again.json()
        assert len(page["items"]) == 50 and page["total"] == 925


def test_queue_conditional_poll_skips_steady_dom_render():
    root = Path(__file__).resolve().parents[1]
    subprocess.run(
        [
            "node",
            str(root / "tests" / "dashboard_queue_conditional_regression.cjs"),
            str(root / "bot" / "web" / "app.js"),
        ],
        check=True,
        cwd=root,
    )
