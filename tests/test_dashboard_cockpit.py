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


@pytest.mark.parametrize(
    "query,anchor,id_filter,expected_page,expected_total,positions",
    [
        ({"page": 1}, None, None, 1, 13, [1, 2, 3]),
        ({"page": 2}, None, None, 2, 13, [4, 5, 6]),
        ({"page": 99}, None, None, 5, 13, [13]),
        ({"page": 1}, 10, None, 4, 13, [10, 11, 12]),
        ({"page": 99}, 2, None, 1, 13, [1, 2, 3]),
        ({"page": 2}, 99, None, 2, 13, [4, 5, 6]),
        ({"page": 1, "priority": "1"}, 8, None, 1, 7, [1, 3, 5]),
        ({"page": 99, "priority": "1"}, 7, None, 2, 7, [7, 9, 11]),
        ({"page": 99, "priority": "1"}, None, None, 3, 7, [13]),
        ({"page": 99, "priority": "0"}, None, None, 2, 6, [8, 10, 12]),
        ({}, None, 4, 1, 1, [4]),
        ({}, None, 99, 1, 0, []),
        ({"page": 99, "q": "not-found"}, None, None, 1, 0, []),
        ({"page": 1, "status": "paused"}, None, None, 1, 2, [4, 9]),
    ],
)
def test_queue_window_retains_absolute_order_and_clamped_pages(
    monkeypatch, query, anchor, id_filter, expected_page, expected_total, positions
):
    entries = {(1, i): [f"fixture {i}", (1, None), []] for i in range(1, 14)}
    meta = {key: {"priority": key[1] % 2, "host_paused": key[1] in (4, 9)}
            for key in entries}
    monkeypatch.setattr(_bot, "queue", entries)
    monkeypatch.setattr(_bot, "queue_meta", meta)
    monkeypatch.setattr(_bot, "queue_scheduler", "fifo")
    query = {**query, "page_size": 3}
    if anchor is not None:
        query["anchor"] = api.identity((1, anchor))
    if id_filter is not None:
        query["id"] = api.identity((1, id_filter))
    stages = {(1, 2): "encoding"}
    result = api._queue_window(query, {(1, 2), (1, 6)}, stages, {(1, 1): 111})
    assert result["page"] == expected_page
    assert result["page_size"] == 3
    assert result["total"] == expected_total
    assert result["queue_total"] == 13
    assert result["movable_start"] == 6
    assert result["idle_count"] == 11
    assert result["hosts"] == []
    assert result["scheduler"] == "fifo"
    assert [item["position"] for item in result["items"]] == positions
    assert [item["id"] for item in result["items"]] == [api.identity((1, i)) for i in positions]
    assert stages == {(1, 2): "encoding"}
    for item in result["items"]:
        pos = item["position"]
        assert item["name"] == f"fixture {pos}"
        assert item["active"] == (pos in (2, 6))
        assert item["stage"] == {2: "encoding", 6: "reserved", 4: "paused", 9: "paused"}.get(pos, "queued")
        assert item["cached_bytes"] == (111 if pos == 1 else None)


def test_default_queue_page_is_bounded(monkeypatch):
    entries = {(1, i): [str(i), (1, None), []] for i in range(300)}
    monkeypatch.setattr(_bot, "queue", entries)
    monkeypatch.setattr(_bot, "queue_meta", {})
    result = api._queue_window({}, set(), {}, {})
    assert result["total"] == 300 and result["queue_total"] == 300
    assert result["page"] == 1 and result["page_size"] == 50
    assert [item["position"] for item in result["items"]] == list(range(1, 51))


def test_filtered_50k_queue_resolves_each_host_once_without_copying_paused_stages(monkeypatch):
    from bot.utils import queue_scheduler

    keys = [(1, idx) for idx in range(50_000)]
    entry = ["Example Straße", (1, None), []]
    meta = {"host_paused": True, "yt_url": "https://www.example.org/file"}
    monkeypatch.setattr(_bot, "queue", dict.fromkeys(keys, entry))
    monkeypatch.setattr(_bot, "queue_meta", dict.fromkeys(keys, meta))
    calls = 0
    original = queue_scheduler.job_host

    def counted_host(entry, meta):
        nonlocal calls
        calls += 1
        return original(entry, meta)

    monkeypatch.setattr(queue_scheduler, "job_host", counted_host)
    stages = {}
    result = api._queue_window(
        {"page": 1000, "page_size": 50, "host": "WWW.EXAMPLE.ORG", "q": "STRASSE"},
        set(), stages, {},
    )
    assert calls == 50_000
    assert stages == {}
    assert result["total"] == 50_000
    assert {item["stage"] for item in result["items"]} == {"paused"}
    assert result["hosts"] == ["example.org"]
    assert len(result["items"]) == 50
    assert result["items"][0]["position"] == 49_951
