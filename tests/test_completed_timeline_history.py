"""A delivered timeline is linked to the exact saved history record."""
from unittest.mock import AsyncMock

import pytest

from bot.config import _bot
from bot.utils import history_utils, job_timeline, storyboard
from bot.web.media import history_id


@pytest.mark.asyncio
@pytest.mark.parametrize("save_success", [True, False])
async def test_history_commit_links_only_confirmed_delivery(monkeypatch, save_success):
    monkeypatch.setattr(_bot, "encode_history", {})
    monkeypatch.setattr(_bot, "job_timeline_enabled", True, raising=False)
    monkeypatch.setattr(_bot, "storyboard_enabled", True, raising=False)
    monkeypatch.setattr(history_utils, "save2db2", AsyncMock(return_value=save_success))
    monkeypatch.setattr("bot.utils.local_db_utils._commit", lambda **kw: True)
    job_timeline.reset_memory()
    storyboard.reset_memory()
    try:
        job_timeline.record_event("synthetic-job", "encoded", persist=False)
        await history_utils.record_encode_history(
            name="synthetic.mkv", input_bytes=500, output_bytes=100,
            elapsed_s=2.0, lineage={"output_chat": 1111, "output_msg": 2222},
            timeline_job_id="synthetic-job",
        )
        timeline = job_timeline.get_timeline("synthetic-job")
        if save_success:
            row = _bot.encode_history["records"][-1]
            hid = history_id(row)
            assert timeline["status"] == "delivered"
            assert timeline["meta"]["history_id"] == hid
            assert job_timeline.get_timeline(hid)["job_id"] == "synthetic-job"
            assert storyboard.get_cached_strip(hid).startswith(b"\xff\xd8")
            assert storyboard.get_cached_strip("synthetic-job") is None
        else:
            assert timeline["status"] == "encoded"
            assert "history_id" not in timeline["meta"]
            assert not _bot.encode_history.get("records")
    finally:
        job_timeline.reset_memory()
        storyboard.reset_memory()


def test_multi_pass_timeline_retains_each_completed_history_identity(monkeypatch):
    monkeypatch.setattr(_bot, "job_timeline_enabled", True, raising=False)
    job_timeline.reset_memory()
    try:
        job_timeline.record_event("same-job", "delivered", meta={"history_id": "first-result"})
        job_timeline.record_event("same-job", "encoded")
        job_timeline.record_event("same-job", "delivered", meta={"history_id": "second-result"})
        first = job_timeline.get_timeline("first-result")
        second = job_timeline.get_timeline("second-result")
        assert first["job_id"] == second["job_id"] == "same-job"
        assert first["meta"]["history_ids"] == ["first-result", "second-result"]
        assert [e["history_id"] for e in first["events"] if e["stage"] == "delivered"] == [
            "first-result", "second-result",
        ]
        first["meta"]["history_ids"].clear()
        assert job_timeline.get_timeline("first-result")["meta"]["history_ids"] == [
            "first-result", "second-result",
        ]
    finally:
        job_timeline.reset_memory()


def test_invalid_timeline_measurements_do_not_create_unserializable_records(monkeypatch):
    monkeypatch.setattr(_bot, "job_timeline_enabled", True, raising=False)
    job_timeline.reset_memory()
    try:
        assert job_timeline.record_event("bad", "encoded", ts=float("nan")) is None
        event = job_timeline.record_event(
            "valid", "encoded", duration_ms=float("inf"), avg_fps=float("nan"),
            peak_ram_mb=float("inf"), ts=123.0,
        )["events"][-1]
        assert event == {"stage": "encoded", "ts": 123.0}
    finally:
        job_timeline.reset_memory()
