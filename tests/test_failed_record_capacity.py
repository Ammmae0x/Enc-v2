"""Never silently discard recoverable terminal jobs at the failed-store boundary."""
from unittest.mock import Mock

import pytest

from bot.workers.auto import transcode as tc, transcode_retry as retry


@pytest.fixture
def store(monkeypatch):
    old = {"queue_id": (1, 1), "name": "old", "job_entry": ["old", (7, None), {}]}
    monkeypatch.setattr(tc._bot, "failed_jobs", [old])
    monkeypatch.setattr(tc._bot, "queue_meta", {})
    monkeypatch.setattr(tc, "_MAX_FAILED_JOBS", 1)
    from bot.utils import quarantine_utils

    quarantine = Mock(return_value=False)
    monkeypatch.setattr(quarantine_utils, "record", quarantine)
    return old, quarantine


def test_full_failed_store_keeps_old_receipt_without_mutating_quarantine(store, monkeypatch):
    old, quarantine = store
    persist = Mock()
    monkeypatch.setattr(tc, "persist_failed_jobs", persist)
    callbacks = []
    with pytest.raises(retry.FailedRecordPersistenceError, match="capacity"):
        retry._record_failed_job((1, 2), "new", "timeout", _callbacks=callbacks)
    assert tc._bot.failed_jobs == [old]
    quarantine.assert_not_called()
    persist.assert_not_called()
    assert callbacks == []


@pytest.mark.parametrize("result", [False, OSError("simulated disk failure")])
def test_failed_write_preserves_previous_receipt_and_suppresses_callbacks(store, monkeypatch, result):
    old, _ = store
    persist = Mock(side_effect=result) if isinstance(result, Exception) else Mock(return_value=result)
    monkeypatch.setattr(tc, "persist_failed_jobs", persist)
    callbacks = []
    with pytest.raises(retry.FailedRecordPersistenceError, match="write unavailable"):
        retry._record_failed_job((1, 1), "updated", "timeout", _callbacks=callbacks)
    assert tc._bot.failed_jobs == [old]
    assert callbacks == []


def test_same_queue_id_can_update_at_capacity(store, monkeypatch):
    monkeypatch.setattr(tc, "persist_failed_jobs", Mock(return_value=True))
    callbacks = []
    updated = retry._record_failed_job((1, 1), "new", "timeout", _callbacks=callbacks)
    assert tc._bot.failed_jobs == [updated]
    assert updated["name"] == "new"
    assert len(callbacks) == 1


@pytest.mark.parametrize("result", [False, OSError("simulated disk failure"), None])
def test_local_write_ack_is_required_before_scheduling_mirror(store, monkeypatch, result):
    monkeypatch.setattr(tc, "_serialize_failed_job_record", lambda item: item)
    writer = Mock(side_effect=result) if isinstance(result, Exception) else Mock(return_value=result)
    mirror = Mock()
    monkeypatch.setattr(tc, "atomic_write_text", writer)
    monkeypatch.setattr(tc, "schedule_mongo_mirror", mirror)
    assert retry.persist_failed_jobs() is (result is None)
    assert mirror.call_count == int(result is None)


@pytest.mark.asyncio
async def test_full_store_pauses_acquisition_without_retiring_job(store, monkeypatch):
    old, _ = store
    pause = Mock()
    monkeypatch.setattr(tc.entime, "ind_pause", False)
    monkeypatch.setattr(tc.entime, "pause_indefinitely", pause)
    queue = {(1, 2): ["new", (1, None), {}]}
    monkeypatch.setattr(tc._bot, "queue", queue)
    with pytest.raises(retry.FailedRecordPersistenceError, match="capacity"):
        await retry.record_failure((1, 2), "new", "timeout", job_val=queue[(1, 2)])
    pause.assert_called_once_with()
    assert tc._bot.failed_jobs == [old]
    assert (1, 2) in queue


def test_actual_receipt_file_is_written_before_returning_success(store, monkeypatch, tmp_path):
    import json

    path = tmp_path / "failed.json"
    monkeypatch.setattr(tc, "FAILED_JOBS_FILE", str(path))
    monkeypatch.setattr(tc, "schedule_mongo_mirror", Mock())
    callbacks = []
    updated = retry._record_failed_job((1, 1), "new", "timeout", _callbacks=callbacks)
    assert updated["name"] == "new"
    assert json.loads(path.read_text())[0]["name"] == "new"
    assert len(callbacks) == 1
