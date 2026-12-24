"""Dashboard reports use the runtime flags and keep tag counting off the loop."""
import threading
from types import SimpleNamespace

import pytest

from bot.utils import storyboard
from bot.web import api, ops


@pytest.mark.parametrize("key", ["wrapped_report_enabled", "job_timeline_enabled", "storyboard_enabled"])
def test_history_flags_follow_startup_until_live_override(monkeypatch, key):
    monkeypatch.setattr(ops.history_utils, "dashboard_history_snapshot", lambda: {"records": []})
    monkeypatch.setattr(ops, "conf", SimpleNamespace(**{key: True}))
    monkeypatch.setattr(ops, "_bot", SimpleNamespace())
    assert ops.history_snapshot({}, ("name",))[key] is True
    setattr(ops._bot, key, False)
    assert ops.history_snapshot({}, ("name",))[key] is False


@pytest.mark.asyncio
async def test_history_tag_counting_runs_in_worker_thread(monkeypatch):
    loop_thread = threading.get_ident()
    calls = []
    record = {"name": "Synthetic clip"}

    def history():
        calls.append(("snapshot", threading.get_ident()))
        return {"records": [record]}

    def count(records):
        calls.append(("count", threading.get_ident()))
        assert records == [record]
        return {"#sample": 1}

    monkeypatch.setattr(api, "dashboard_history_snapshot", history)
    monkeypatch.setattr(storyboard, "tag_summary", count)
    assert await api.snapshot("/api/history/tags", {}) == {"ok": True, "counts": {"#sample": 1}}
    assert [label for label, _ in calls] == ["snapshot", "count"]
    assert all(thread_id != loop_thread for _, thread_id in calls)
    assert calls[0][1] == calls[1][1]
