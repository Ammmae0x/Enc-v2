"""Cancellation cannot release backup admission while an owned thread runs."""

import asyncio
import threading
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from bot import batch_lock, queue_lock
from bot.config import _bot, conf
from bot.utils import backup_utils, db_utils
from bot.web import ops
from bot.workers.auto import maintenance


@pytest.mark.parametrize("repeat", [False, True])
async def test_export_cancellation_keeps_state_locks(monkeypatch, repeat):
    entered = asyncio.Event()
    release = threading.Event()
    finished = threading.Event()
    loop = asyncio.get_running_loop()

    def blocked(**kwargs):
        loop.call_soon_threadsafe(entered.set)
        try:
            assert release.wait(5)
            return {"queue": []}
        finally:
            finished.set()

    monkeypatch.setattr(_bot, "queue", {})
    monkeypatch.setattr(_bot, "queue_meta", {})
    monkeypatch.setattr(_bot, "batch_queue", {})
    monkeypatch.setattr(_bot, "failed_jobs", [])
    monkeypatch.setattr(backup_utils, "build_backup_payload", blocked)
    task = asyncio.create_task(db_utils.export_portable_backup())
    try:
        await asyncio.wait_for(entered.wait(), 2)
        task.cancel()
        await asyncio.sleep(0)
        if repeat:
            task.cancel()
            await asyncio.sleep(0)
        assert queue_lock.locked() and batch_lock.locked()
        assert not task.done()
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        assert await asyncio.to_thread(finished.wait, 2)
    assert task.cancelled()
    assert not queue_lock.locked() and not batch_lock.locked()


@pytest.mark.parametrize("entry", ["dashboard", "scheduled"])
@pytest.mark.parametrize("repeat", [False, True])
async def test_cancelled_compression_keeps_backup_admission(monkeypatch, entry, repeat):
    entered = asyncio.Event()
    release = threading.Event()
    finished = threading.Event()
    loop = asyncio.get_running_loop()
    lock = asyncio.Lock()
    monkeypatch.setattr(maintenance, "_backup_lock", lock)
    monkeypatch.setattr(db_utils, "export_portable_backup", AsyncMock(return_value={"queue": []}))

    def blocked():
        loop.call_soon_threadsafe(entered.set)
        try:
            assert release.wait(5)
        finally:
            finished.set()

    target_paths = []
    worker_observed = []
    if entry == "dashboard":
        def chunks(*args, **kwargs):
            blocked()
            yield b"{}"
        monkeypatch.setattr(backup_utils, "iter_backup_bytes", chunks)
        task = asyncio.create_task(ops.build_gzip_backup_with_warnings())
    else:
        monkeypatch.setattr(conf, "OWNER", "123456789")
        def compress(_payload, target):
            target_paths.append(Path(target))
            Path(target).write_bytes(b"partial")
            blocked()
            worker_observed.append(Path(target).is_file())
        monkeypatch.setattr(maintenance, "_compress", compress)
        task = asyncio.create_task(maintenance.send_backup(123456789))

    try:
        await asyncio.wait_for(entered.wait(), 2)
        task.cancel()
        await asyncio.sleep(0)
        if repeat:
            task.cancel()
            await asyncio.sleep(0)
        assert lock.locked(), "cancelled compression released shared backup admission"
        assert not task.done()
        assert all(path.is_file() for path in target_paths)
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        assert await asyncio.to_thread(finished.wait, 2)
    assert task.cancelled()
    assert not lock.locked()
    assert worker_observed == ([True] if entry == "scheduled" else [])
    assert all(not path.parent.exists() for path in target_paths)
