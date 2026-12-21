"""Clear must not release a stranded quarantined job when storage refuses the write."""

import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from bot.config import _bot
from bot.utils import db_utils, quarantine_utils
from bot.workers.auto import transcode

QID = (1, 71)


@pytest.fixture
def stranded(monkeypatch, tmp_path):
    entry = ["sample.torrent", (1, None), ("", "", ("qb", "batch."), None, (True, None))]
    config_path = tmp_path / "quarantine.json"
    monkeypatch.setattr(quarantine_utils, "STORE", config_path)
    monkeypatch.setattr(_bot, "quarantine", {})
    monkeypatch.setattr(_bot, "quarantine_max_failures", 1)
    transcode._record_failed_job(QID, entry[0], "corrupt", job_val=entry, err_type="INPUT_INVALID")
    _bot.queue[QID] = entry
    _bot.queue_meta[QID] = {"priority": 1}
    _bot.batch_queue[QID] = [NS(file_list=["sample.mkv"]), {0: 1}]
    return config_path, quarantine_utils.key(QID), config_path.read_bytes()


@pytest.mark.parametrize("failure", [False, OSError("disk unavailable"), asyncio.CancelledError()])
async def test_clear_keeps_both_records_when_queue_save_fails(monkeypatch, stranded, failure):
    path, token, previous = stranded
    save = AsyncMock(side_effect=failure) if isinstance(failure, BaseException) else AsyncMock(return_value=failure)
    for name in ("save2db", "save2db_queue_and_batches"):
        monkeypatch.setattr(db_utils, name, save)
    operation = quarantine_utils.command(["quarantine", "clear", token])
    if isinstance(failure, asyncio.CancelledError):
        with pytest.raises(asyncio.CancelledError):
            await operation
    else:
        assert (await operation).startswith("Queue save failed")
    assert token in quarantine_utils.held_rows()
    assert QID in _bot.queue and QID in _bot.batch_queue
    assert path.read_bytes() == previous


async def test_clear_writes_clean_queue_before_releasing_hold(monkeypatch, stranded):
    path, token, _previous = stranded

    async def save():
        assert token in quarantine_utils.held_rows()
        assert QID not in _bot.queue and QID not in _bot.batch_queue
        return True

    writer = AsyncMock(side_effect=save)
    for name in ("save2db", "save2db_queue_and_batches"):
        monkeypatch.setattr(db_utils, name, writer)
    assert (await quarantine_utils.command(["quarantine", "clear", token])).startswith("Cleared 1")
    writer.assert_awaited_once()
    assert token not in quarantine_utils.held_rows()
    assert QID not in _bot.queue and QID not in _bot.batch_queue
    assert path.read_text().strip() == "{}"


async def test_clear_restores_queue_if_quarantine_write_fails(monkeypatch, stranded):
    path, token, previous = stranded
    seen = []

    async def save():
        seen.append((QID in _bot.queue, QID in _bot.batch_queue))
        return True

    for name in ("save2db", "save2db_queue_and_batches"):
        monkeypatch.setattr(db_utils, name, save)
    monkeypatch.setattr(quarantine_utils, "atomic_write_text", lambda *_: False)
    with pytest.raises(OSError):
        await quarantine_utils.command(["quarantine", "clear", token])

    assert seen == [(False, False), (True, True)]
    assert _bot.queue_meta[QID] == {"priority": 1}
    assert token in quarantine_utils.held_rows()
    assert path.read_bytes() == previous


@pytest.mark.parametrize("config_fails", [False, True])
async def test_clear_queue_and_batch_after_reopening_sqlite(monkeypatch, stranded, tmp_path, config_fails):
    from bot.utils import local_db_utils
    from bot.utils.sqlite_state import State

    _path, token, _previous = stranded
    state_path = tmp_path / "queue.sqlite3"
    paths = {name: tmp_path / name for name in ("queue", "queue_meta", "batches")}
    state = State(state_path, paths)
    monkeypatch.setattr(local_db_utils, "_state", state)
    monkeypatch.setattr(db_utils, "database", None)
    for name in ("_db_write_locks", "_db_write_seq", "_db_written_seq", "_pending_write_data"):
        monkeypatch.setattr(db_utils, name, {})
    try:
        state.write(queue=_bot.queue, queue_meta=_bot.queue_meta, batches=_bot.batch_queue)
        if config_fails:
            monkeypatch.setattr(quarantine_utils, "atomic_write_text", lambda *_: False)
            with pytest.raises(OSError):
                await quarantine_utils.command(["quarantine", "clear", token])
        else:
            assert (await quarantine_utils.command(["quarantine", "clear", token])).startswith("Cleared 1")
    finally:
        state.close()

    fresh = State(state_path, paths)
    try:
        for section in ("queue", "queue_meta", "batches"):
            assert (QID in fresh.read(section)) is config_fails
    finally:
        fresh.close()
    assert (token in quarantine_utils.held_rows()) is config_fails
