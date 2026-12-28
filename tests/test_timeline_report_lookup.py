"""History's timeline detail should find any retained report, not just 40 recent jobs."""
import pytest

from bot.config import _bot
from bot.utils import job_timeline
from bot.web import api


@pytest.mark.asyncio
async def test_timeline_history_lookup_finds_old_link_without_bulk_payload(monkeypatch):
    job_timeline.reset_memory()
    monkeypatch.setattr(_bot, "job_timeline_enabled", True, raising=False)
    monkeypatch.setattr(job_timeline, "_ensure_loaded_locked", lambda: True)
    try:
        job_timeline.record_event("old", "delivered", meta={"history_id": "first"}, ts=1)
        job_timeline.record_event("old", "delivered", meta={"history_id": "second"}, ts=2)
        for i in range(45):
            job_timeline.record_event(f"recent-{i}", "queued", ts=i+3)
        listing = await api.snapshot("/api/timelines", {})
        assert len(listing["items"]) == 40
        assert all(item["job_id"] != "old" for item in listing["items"])
        for history_id in ("first", "second"):
            result = await api.snapshot("/api/timelines", {"job_id": history_id})
            assert [item["job_id"] for item in result["items"]] == ["old"]
            assert result["items"][0]["meta"]["history_ids"] == ["first", "second"]
        assert (await api.snapshot("/api/timelines", {"job_id": "missing"}))["items"] == []
        monkeypatch.setattr(_bot, "job_timeline_enabled", False, raising=False)
        assert (await api.snapshot("/api/timelines", {"job_id": "first"}))["items"] == []
    finally:
        job_timeline.reset_memory()


def test_timeline_report_browser_selects_older_history_link():
    import shutil
    import subprocess
    from pathlib import Path

    node = shutil.which("node")
    if not node:
        pytest.skip("Node is needed for timeline renderer regression")
    subprocess.run([node, str(Path(__file__).with_name("timeline_report_lookup.cjs"))],
                   check=True, timeout=15)


@pytest.mark.asyncio
@pytest.mark.parametrize("meta", [{}, {"history_ids": ["unrelated"]}, None])
async def test_exact_retained_delivery_recovers_missing_link_metadata(monkeypatch, meta):
    raw = [
        {"job_id": "older", "meta": meta, "events": [
            {"stage": "encoded", "ts": 1, "history_id": "not-a-delivery"},
            {"stage": "delivered", "ts": 2, "history_id": "selected", "duration_ms": 10},
        ]},
        {"job_id": "newer", "meta": {"history_id": "selected", "history_ids": ["aged"]},
         "events": [{"stage": "encoded", "ts": 3}]},
    ]
    from copy import deepcopy

    before = deepcopy(raw)
    job_timeline.reset_memory()
    monkeypatch.setattr(_bot, "job_timeline_enabled", True, raising=False)
    monkeypatch.setattr("bot.utils.media_report_store.read_media_store", lambda *_: (True, raw))
    try:
        for target, expected in [("selected", ["older"]), ("aged", ["newer"]),
                                 ("not-a-delivery", []), ("older", ["older"])]:
            report = await api.snapshot("/api/timelines", {"job_id": target})
            assert [item["job_id"] for item in report["items"]] == expected
        assert raw == before
    finally:
        job_timeline.reset_memory()


@pytest.mark.asyncio
async def test_delivery_event_without_any_metadata_is_still_findable(monkeypatch):
    job_timeline.reset_memory()
    monkeypatch.setattr(_bot, "job_timeline_enabled", True, raising=False)
    monkeypatch.setattr("bot.utils.media_report_store.read_media_store", lambda *_: (True, [
        {"job_id": "old", "events": [{"stage": "delivered", "history_id": "result", "ts": 2}]}
    ]))
    try:
        report = await api.snapshot("/api/timelines", {"job_id": "result"})
        assert [row["job_id"] for row in report["items"]] == ["old"]
        assert report["items"][0]["events"][0]["history_id"] == "result"
    finally:
        job_timeline.reset_memory()
