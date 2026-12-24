"""An ordinary failure timeline uses the encode ID and releases the config lock."""
from unittest.mock import Mock

import pytest

from bot import config_lock
from bot.utils import job_timeline
from bot.workers.auto import transcode, transcode_retry


@pytest.mark.asyncio
async def test_timeline_receives_correct_attempt_after_failure_lock_released(monkeypatch):
    monkeypatch.setattr(transcode, "_record_failed_job", lambda *a, **kw: {"name": "synthetic"})
    monkeypatch.setattr(job_timeline, "is_enabled", lambda: True)
    seen = []
    def record(*args, **kwargs):
        seen.append((args, kwargs, config_lock.locked()))
    monkeypatch.setattr(job_timeline, "record_event", record)
    result = await transcode_retry.record_failure(
        queue_id=(11, 22), name="synthetic.mkv", reason="synthetic failure",
        timeline_job_id="attempt-42", err_type="ENCODE",
    )
    assert result == {"name": "synthetic"}
    assert seen == [(("attempt-42", "failed"), {"detail": "synthetic failure", "meta": {"name": "synthetic.mkv"}, "persist": True}, False)]


@pytest.mark.asyncio
async def test_cancelled_record_does_not_record_failure_timeline(monkeypatch):
    monkeypatch.setattr(transcode, "_record_failed_job", lambda *a, **kw: None)
    monkeypatch.setattr(job_timeline, "is_enabled", lambda: True)
    record = Mock()
    monkeypatch.setattr(job_timeline, "record_event", record)
    await transcode_retry.record_failure((11, 22), "synthetic", "cancelled", err_type="CANCELLED")
    record.assert_not_called()
