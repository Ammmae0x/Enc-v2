"""Cancellation must not release an owned local database write or rollback."""

import asyncio
import threading
from contextlib import closing

import pytest

from bot.utils import db_utils
from bot.utils.sqlite_state import State, WriteReceipt


@pytest.mark.parametrize("store_kind", ["queue", "combined"])
@pytest.mark.parametrize("cancel_count", [1, 2, 3])
async def test_local_write_settles_before_cancellation(tmp_path, store_kind, cancel_count):
    initial = {"queue_meta": {(1, 2): {"title": "old"}}}
    updated = {"queue_meta": {(1, 2): {"title": "new"}, (1, 3): {"title": "other"}}}
    if store_kind == "combined":
        initial["batches"] = {(1, 4): ["old", 1]}
        updated["batches"] = {(1, 5): ["new", 2]}
    paths = {name: tmp_path / f"{name}.pkl" for name in initial}
    started, release, finished = threading.Event(), threading.Event(), threading.Event()
    with closing(State(tmp_path / "state.db", paths)) as state:
        state.write(**initial)

        def writer():
            started.set()
            try:
                assert release.wait(5)
                state.write(**updated)
                return True
            finally:
                finished.set()

        task = asyncio.create_task(db_utils._save_local(writer))
        try:
            assert await asyncio.to_thread(started.wait, 3)
            for _ in range(cancel_count):
                task.cancel()
                await asyncio.sleep(0.02)
            assert not task.done(), "cancel returned before the SQLite writer finished"
        finally:
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert await asyncio.to_thread(finished.wait, 3)

        for store, rows in initial.items():
            assert state.read(store) == rows


@pytest.mark.parametrize("cancel_count", [1, 2])
async def test_local_rollback_settles_before_later_cancellation(tmp_path, monkeypatch, cancel_count):
    initial = {(1, 2): {"title": "old"}}
    updated = {(1, 3): {"title": "new"}}
    started, release = threading.Event(), threading.Event()
    restoring, restore_release, restored = threading.Event(), threading.Event(), threading.Event()
    original_rollback = WriteReceipt.rollback

    def rollback(receipt):
        restoring.set()
        try:
            assert restore_release.wait(5)
            original_rollback(receipt)
        finally:
            restored.set()

    monkeypatch.setattr(WriteReceipt, "rollback", rollback)
    with closing(State(tmp_path / "state.db", {"queue_meta": tmp_path / "meta.pkl"})) as state:
        state.write(queue_meta=initial)

        def writer():
            started.set()
            assert release.wait(5)
            state.write(queue_meta=updated)
            return True

        task = asyncio.create_task(db_utils._save_local(writer))
        try:
            assert await asyncio.to_thread(started.wait, 3)
            task.cancel()
            release.set()
            assert await asyncio.to_thread(restoring.wait, 3)
            for _ in range(cancel_count):
                task.cancel()
                await asyncio.sleep(0.02)
            assert not task.done(), "cancel returned while receipt rollback was still running"
            assert state.read("queue_meta") == updated
        finally:
            release.set()
            restore_release.set()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert await asyncio.to_thread(restored.wait, 3)
        assert state.read("queue_meta") == initial


@pytest.mark.parametrize("outcome", ["false", "error"])
async def test_cancelled_noncommitted_local_write_is_not_rolled_back(monkeypatch, outcome):
    started, release = threading.Event(), threading.Event()

    def writer():
        started.set()
        assert release.wait(5)
        if outcome == "error":
            raise RuntimeError("write failed")
        return False

    def rollback(receipt):
        pytest.fail("a failed write must not start a receipt rollback")

    monkeypatch.setattr(WriteReceipt, "rollback", rollback)
    task = asyncio.create_task(db_utils._save_local(writer))
    try:
        assert await asyncio.to_thread(started.wait, 3)
        task.cancel()
        await asyncio.sleep(0.02)
        task.cancel()
        await asyncio.sleep(0.02)
        assert not task.done()
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task


async def test_local_rollback_failure_is_not_hidden_by_later_cancel(monkeypatch):
    started, release = threading.Event(), threading.Event()
    restoring, restore_release = threading.Event(), threading.Event()

    def writer():
        started.set()
        assert release.wait(5)
        return True

    def rollback(receipt):
        restoring.set()
        assert restore_release.wait(5)
        raise RuntimeError("rollback failed")

    monkeypatch.setattr(WriteReceipt, "rollback", rollback)
    task = asyncio.create_task(db_utils._save_local(writer))
    try:
        assert await asyncio.to_thread(started.wait, 3)
        task.cancel()
        release.set()
        assert await asyncio.to_thread(restoring.wait, 3)
        task.cancel()
        await asyncio.sleep(0.02)
        assert not task.done()
    finally:
        release.set()
        restore_release.set()
        with pytest.raises(RuntimeError, match="rollback failed"):
            await task


@pytest.mark.parametrize("value", [True, False, None])
async def test_uncancelled_local_write_preserves_result(value):
    assert await db_utils._save_local(lambda: value) is value
