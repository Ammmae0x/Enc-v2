"""Live telemetry and bounded projections from queues larger than mobile memory budgets."""

import pytest
from aiohttp import web

from bot.config import _bot
from bot.web import api


async def test_queue_window(monkeypatch):
    entries = {(1, i): [str(i), (1, None), []] for i in range(2501)}
    meta = {
        k: dict(yt_url="https://example.org/file", priority=k[1] % 2, preset="demo")
        for k in entries
    }
    monkeypatch.setattr(_bot, "queue", entries)
    monkeypatch.setattr(_bot, "queue_meta", meta)
    monkeypatch.setattr(_bot, "queue_scheduler", "sjf")
    monkeypatch.setattr(api, "list_preset_names", lambda: ["demo"])
    monkeypatch.setattr(api, "dashboard_ready_sizes", dict)
    query = dict(
        page="2", page_size="30", priority="1", host="example.org", preset="demo"
    )
    page = await api.snapshot("/api/queue", query)
    assert page["total"] == 1250 and page["queue_total"] == 2501
    assert page["hosts"] == ["example.org"] and page["scheduler"] == "sjf"
    assert len(page["items"]) == 30 and page["items"][0]["position"] == 62
    assert (
        await api.snapshot("/api/queue", dict(query, since=page["snapshot_token"]))
    )["unchanged"]
    meta[1, 61]["host_paused"] = True
    assert (await api.snapshot("/api/queue", dict(query, status="paused")))["items"][0][
        "stage"
    ] == "paused"
    assert (
        len((await api.snapshot("/api/queue", dict(page=1, page_size=5000)))["items"])
        == 250
    )
    with pytest.raises(web.HTTPBadRequest):
        await api.snapshot("/api/queue", dict(page="nan"))


def test_telemetry(monkeypatch):
    from bot.utils import encode_ram_state, telemetry

    monkeypatch.setattr(telemetry, "read_container_cpu_percent", lambda: 37.0)
    monkeypatch.setattr(encode_ram_state, "cooldown", lambda: 123)
    data = api.overview()
    assert data["cpu_pct"] == 37
    assert data["oom_cooldown_s"] == 123
    assert data["governor"] in ("LOW_USAGE", "MODERATE", "PRESSURE")
    assert isinstance(data["circuits"], list)
