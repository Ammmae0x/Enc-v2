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
