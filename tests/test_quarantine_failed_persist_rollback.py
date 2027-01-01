"""Regression tests preventing quarantine/failed_jobs split-brain on failed persistence."""

from __future__ import annotations

import json

import pytest

from bot.config import _bot
from bot.utils import db_utils, quarantine_utils
from bot.workers.auto import transcode, transcode_retry


def _entry(name: str):
    return [name, (1, None), (0, 0, ("tg", None), 0, (False, None))]


@pytest.mark.asyncio
async def test_record_failure_rolls_back_quarantine_hold_and_mirror_when_failed_persist_fails(
    monkeypatch, tmp_path
):
    q_store = tmp_path / ".quarantine.json"
    bad_failed_dir = tmp_path / "unwritable_failed_dir"
    bad_failed_dir.mkdir()

    monkeypatch.setattr(quarantine_utils, "STORE", q_store)
    monkeypatch.setattr(transcode, "FAILED_JOBS_FILE", str(bad_failed_dir))
    monkeypatch.setattr(_bot, "queue", {}, raising=False)
    monkeypatch.setattr(_bot, "queue_meta", {}, raising=False)
    monkeypatch.setattr(_bot, "failed_jobs", [], raising=False)
    monkeypatch.setattr(_bot, "quarantine", {}, raising=False)
    monkeypatch.setattr(_bot, "quarantine_max_failures", 3, raising=False)
    monkeypatch.setattr(db_utils, "database", "mongodb://example.invalid/test")

    scheduled: list[tuple[str, object]] = []

    def _capture_start(db, state):
        scheduled.append((db, state.payload))

    monkeypatch.setattr(db_utils, "_start_mirror", _capture_start)
    monkeypatch.setattr(db_utils, "_has_unhydrated_mongo_keys", lambda *keys: [])

    qid = (901, 1)
    tok = quarantine_utils.key(qid)
    _bot.queue[qid] = _entry("corrupt.mkv")
    _bot.queue_meta[qid] = {"priority": 1}

    seed = {
        "queue_id": qid,
        "name": "corrupt.mkv",
        "reason": "moov atom not found",
        "err_type": "INPUT_INVALID",
        "category": "CORRUPT_MEDIA",
        "is_transient": False,
        "job_entry": _bot.queue[qid],
        "queue_meta": {"priority": 1},
    }
    quarantine_utils.record(seed)
    quarantine_utils.record(seed)
    rev_before = quarantine_utils.queue_revision()
    disk_before = json.loads(q_store.read_text(encoding="utf-8"))
    assert disk_before[tok]["count"] == 2
    assert disk_before[tok]["held"] is False
    scheduled.clear()

    with pytest.raises(transcode_retry.FailedRecordPersistenceError):
        await transcode_retry.record_failure(
            qid,
            "corrupt.mkv",
            "moov atom not found",
            job_val=_bot.queue[qid],
            err_type="INPUT_INVALID",
        )

    # Queue job retained, failed_jobs untouched, AND quarantine memory/disk/revision/Mongo mirror rolled back!
    assert qid in _bot.queue
    assert _bot.failed_jobs == []
    assert _bot.quarantine[tok]["count"] == 2
    assert _bot.quarantine[tok]["held"] is False
    assert quarantine_utils.queue_revision() == rev_before
    disk_after = json.loads(q_store.read_text(encoding="utf-8"))
    assert disk_after == disk_before
    assert scheduled == [], f"Phantom mirror(s) scheduled after rollback: {scheduled}"


@pytest.mark.asyncio
async def test_record_failure_rolls_back_first_quarantine_file_on_persist_exception(
    monkeypatch, tmp_path
):
    q_store = tmp_path / ".quarantine.json"
    monkeypatch.setattr(quarantine_utils, "STORE", q_store)
    monkeypatch.setattr(_bot, "queue", {}, raising=False)
    monkeypatch.setattr(_bot, "queue_meta", {}, raising=False)
    monkeypatch.setattr(_bot, "failed_jobs", [], raising=False)
    monkeypatch.setattr(_bot, "quarantine", {}, raising=False)
    monkeypatch.setattr(_bot, "quarantine_max_failures", 3, raising=False)
    monkeypatch.setattr(db_utils, "database", "")

    def _boom():
        raise OSError("simulated disk full")

    monkeypatch.setattr(transcode, "persist_failed_jobs", _boom)

    qid = (902, 2)
    _bot.queue[qid] = _entry("first.mkv")
    _bot.queue_meta[qid] = {"priority": 1}
    rev_before = quarantine_utils.queue_revision()
    assert not q_store.exists()

    with pytest.raises(transcode_retry.FailedRecordPersistenceError):
        await transcode_retry.record_failure(
            qid,
            "first.mkv",
            "moov atom not found",
            job_val=_bot.queue[qid],
            err_type="INPUT_INVALID",
        )

    assert qid in _bot.queue
    assert _bot.failed_jobs == []
    assert _bot.quarantine == {}
    assert quarantine_utils.queue_revision() == rev_before
    assert not q_store.exists()
