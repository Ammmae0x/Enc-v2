"""A save must not persist changes from another request that can still roll back."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from bot import batch_lock, queue_lock
from bot.config import _bot
from bot.utils import db_utils, local_db_utils, mongo_blob
from bot.utils.queue_utils import QueueSnapshot
from bot.utils.sqlite_state import State
from bot.web import api, intake

ACTIVE = (42, 1)
ADDED = (42, 2)


def job(name):
    return [name, (42, None), ("", "", ("tg", "None"), None, (False, None))]


@pytest.fixture
def local_queue(tmp_path, monkeypatch):
    paths = {name: tmp_path / name for name in ("queue", "queue_meta", "batches")}
    path = tmp_path / "state.sqlite3"
    state = State(path, paths)
    monkeypatch.setattr(local_db_utils, "_state", state)
    monkeypatch.setattr(db_utils, "database", None)
    for name in ("_db_write_locks", "_db_write_seq", "_db_written_seq", "_pending_write_data"):
        monkeypatch.setattr(db_utils, name, {})
    monkeypatch.setattr(_bot, "queue", {ACTIVE: job("running.mkv")})
    monkeypatch.setattr(_bot, "queue_meta", {})
    monkeypatch.setattr(_bot, "batch_queue", {})
    monkeypatch.setattr(_bot, "queue_version", 0)
    state.write(queue=_bot.queue, queue_meta={}, batches={})
    try:
        yield path, paths
    finally:
        state.close()


async def wait_for_queue_snapshot(seq):
    async with asyncio.timeout(2):
        while db_utils._db_write_seq.get("queue", 0) < seq:
            await asyncio.sleep(0)


@pytest.mark.asyncio
@pytest.mark.parametrize("older_paired", [False, True])
@pytest.mark.parametrize("mutation", ["dashboard", "paired"])
async def test_cancelled_mutation_is_not_committed_by_older_writer(
    local_queue, monkeypatch, older_paired, mutation
):
    path, paths = local_queue
    url = "https://example.com/cancelled.mkv"
    monkeypatch.setattr(
        intake, "resolve_and_validate_public_http_url", AsyncMock(return_value=url)
    )

    async def insert_batch():
        async with queue_lock, batch_lock:
            before = QueueSnapshot(batches=True)
            _bot.queue[ADDED] = job("cancelled-batch.mkv")
            _bot.queue_meta[ADDED] = {"priority": 1}
            _bot.batch_queue[ADDED] = [SimpleNamespace(file_list=["ep.mkv"]), {0: 1}]
            return await before.persist(db_utils.save2db_queue_and_batches)

    old_save = db_utils.save2db_queue_and_batches if older_paired else db_utils.save2db
    async with db_utils._get_db_write_lock("queue"):
        older = asyncio.create_task(old_save())
        await wait_for_queue_snapshot(1)
        newer = asyncio.create_task(
            intake.enqueue_direct_url(
                {"url": url}, identity_fn=api.identity, save_fn=db_utils.save2db
            )
            if mutation == "dashboard" else insert_batch()
        )
        await wait_for_queue_snapshot(2)
        assert len(_bot.queue) == 2
        newer.cancel()
        with pytest.raises(asyncio.CancelledError):
            await newer
        assert list(_bot.queue) == [ACTIVE]
        assert not _bot.queue_meta
        assert not _bot.batch_queue

    assert await asyncio.wait_for(older, 2) is True
    # Read through a fresh SQLite connection, not the writer's in-memory state.
    fresh = State(path, paths)
    try:
        assert list(fresh.read("queue")) == [ACTIVE]
        assert not fresh.read("queue_meta")
        assert not fresh.read("batches")
    finally:
        fresh.close()


@pytest.mark.parametrize("case", ["before", "once", "twice", "failure", "unknown"])
@pytest.mark.parametrize("paired", [False, True])
async def test_mongo_queue_settlement(local_queue, monkeypatch, case, paired):
    import threading

    started, release = threading.Event(), threading.Event()
    primary = {}
    writes = []

    def update(query, doc, upsert):
        writes.append(doc)
        started.set()
        assert release.wait(3)
        if case == "failure":
            raise ValueError("rejected")
        if case == "unknown" and len(writes) == 1:
            raise TimeoutError()
        primary.update(doc["$set"])

    monkeypatch.setattr(db_utils, "database", True)
    monkeypatch.setattr(db_utils, "_unsettled", {}, raising=False)
    collection = SimpleNamespace(update_one=update, find_one=lambda *_: primary, delete_many=Mock())
    monkeypatch.setattr(db_utils, "queuedb", collection)
    _bot.queue.clear()
    save = db_utils.save2db_queue_and_batches if paired else db_utils.save2db

    async def insert():
        async with queue_lock, batch_lock:
            before = QueueSnapshot(batches=True)
            _bot.queue[ADDED] = job("new")
            _bot.queue_meta[ADDED] = {"priority": 1}
            return await before.persist(save)

    lock = db_utils._get_db_write_lock("queue")
    if case == "before":
        await lock.acquire()
    task = asyncio.create_task(insert())
    if case == "before":
        await wait_for_queue_snapshot(1)
    else:
        assert await asyncio.to_thread(started.wait, 2)
    task.cancel()
    await asyncio.sleep(0)
    if case == "twice":
        task.cancel()
        await asyncio.sleep(0)
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    if case == "before":
        lock.release()
    if case == "unknown":
        assert ADDED in _bot.queue
        assert await db_utils.reconcile_queue_writes() is None
        assert len(writes) == 2
        assert writes[1] == writes[0]
        assert not db_utils.queue_write_pending()
    expected = int(case not in ("failure", "before"))
    assert len(_bot.queue) == len(_bot.queue_meta) == expected
    assert len(mongo_blob.decode_mongo_field(collection, "queue", primary.get("queue"), default={})) == expected
    for store in (["queue", "batches"] if paired else ["queue"]):
        assert bool(db_utils._db_written_seq.get(store)) == bool(expected)


async def test_failed_mirror_retries_latest_after_task_exit(monkeypatch, tmp_path):
    monkeypatch.setattr(db_utils, "database", True)
    monkeypatch.setattr(db_utils, "_mirror_states", {}, raising=False)
    old, release = asyncio.Event(), asyncio.Event()
    path = tmp_path / "presets.json"
    available = False

    async def write(value, db):
        if value == "old":
            old.set()
            await release.wait()
        elif not available:
            return False
        path.write_text(value)
        return True

    monkeypatch.setattr(db_utils, "save2db2", write)
    db_utils.schedule_mongo_mirror("old", "presets")
    await old.wait()
    db_utils.schedule_mongo_mirror("latest", "presets")
    await asyncio.sleep(0)
    release.set()
    await asyncio.gather(*db_utils._PENDING_MIRRORS)
    await asyncio.sleep(0)
    assert not db_utils._PENDING_MIRRORS
    assert not await db_utils.flush_mongo_mirrors()
    assert db_utils.mongo_mirror_status("presets") == "pending"
    available = True
    assert await db_utils.flush_mongo_mirrors()
    assert path.read_text() == "latest"
    assert db_utils.mongo_mirror_status("presets") == "acknowledged"
