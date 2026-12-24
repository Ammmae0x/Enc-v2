"""Local failure reports use attempt identity and do not hold configuration locks."""
import asyncio
from unittest.mock import Mock

import pytest

from bot import config_lock
from bot.utils import alerts_hub, job_timeline
from bot.workers.auto import transcode, transcode_retry


def test_recent_failure_window_ignores_old_cancelled_and_unknown_timestamps():
    rows = [
        {"timestamp": 1000, "category": "OOM"},
        {"timestamp": 1590, "category": "OOM"},
        {"timestamp": 1580, "category": "ERROR"},
        {"timestamp": 1599, "category": "OOM", "err_type": "CANCELLED"},
        {"timestamp": 2000, "category": "OOM"},
        {"timestamp": "bad", "category": "OOM"},
        {"timestamp": 999, "category": "OOM"},
    ]
    assert transcode_retry._recent_failure_metrics(rows, now=1600) == {
        "recent_failures": 3, "oom_events_recent": 2,
    }


@pytest.mark.asyncio
async def test_failure_report_uses_attempt_id_and_releases_lock_before_notification(monkeypatch):
    entered, resume = asyncio.Event(), asyncio.Event()
    timeline = Mock()
    monkeypatch.setattr(transcode, "_record_failed_job", lambda *a, **kw: {"name": "synthetic"})
    monkeypatch.setattr(job_timeline, "is_enabled", lambda: True)
    monkeypatch.setattr(job_timeline, "record_event", timeline)
    monkeypatch.setattr(alerts_hub, "is_enabled", lambda: True)

    async def report(metrics):
        entered.set()
        await resume.wait()

    monkeypatch.setattr(alerts_hub, "evaluate_and_notify", report)
    pending = asyncio.create_task(transcode_retry.record_failure(
        queue_id=(11, 22), name="synthetic.mkv", reason="synthetic failure",
        timeline_job_id="attempt-42", err_type="ENCODE",
    ))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        # If reporting still held the lock this acquisition would time out.
        await asyncio.wait_for(config_lock.acquire(), 1)
        config_lock.release()
        timeline.assert_called_once_with(
            "attempt-42", "failed", detail="synthetic failure",
            meta={"name": "synthetic.mkv"}, persist=True,
        )
    finally:
        resume.set()
        assert await pending == {"name": "synthetic"}


@pytest.mark.asyncio
async def test_cancelled_failure_record_does_not_send_optional_reports(monkeypatch):
    monkeypatch.setattr(transcode, "_record_failed_job", lambda *a, **kw: None)
    monkeypatch.setattr(job_timeline, "is_enabled", lambda: True)
    timeline = Mock()
    monkeypatch.setattr(job_timeline, "record_event", timeline)
    monkeypatch.setattr(alerts_hub, "is_enabled", lambda: True)
    def unexpected(*a, **kw):
        raise AssertionError("Cancellation should not send notification")
    notify = Mock(side_effect=unexpected)
    monkeypatch.setattr(alerts_hub, "evaluate_and_notify", notify)
    await transcode_retry.record_failure((11, 22), "synthetic", "cancelled", err_type="CANCELLED")
    timeline.assert_not_called()
    notify.assert_not_called()
