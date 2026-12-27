"""A cancelled sort must not read live queue/batch rows outside their locks."""

import asyncio
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot import batch_lock, queue_lock
from bot.config import _bot
from bot.utils import queue_utils
from bot.workers.handlers import queue, queue_bulk


@pytest.mark.parametrize("block_name", ["clip 2", "part 2"])
@pytest.mark.parametrize("repeat", [False, True])
async def test_sort_cancellation_keeps_worker_read_ownership(monkeypatch, block_name, repeat):
    _bot.queue.update({1: ["active"], 2: ["clip 2"], 3: ["clip 1"]})
    _bot.batch_queue[2] = [
        SimpleNamespace(file_list=["part 2", "part 1"]),
        {0: 1, 1: 1},
    ]
    before = list(_bot.queue), list(_bot.batch_queue[2][1])
    initial_revision = _bot.queue_version
    save = AsyncMock(return_value=True)
    monkeypatch.setattr(queue, "save2db_queue_and_batches", save)
    monkeypatch.setattr(queue, "save2db", save)
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    released = threading.Event()
    worker_finished = threading.Event()
    original_key = queue_utils.natural_episode_sort_key

    def blocking_key(name):
        if name == block_name:
            loop.call_soon_threadsafe(entered.set)
            try:
                if not released.wait(5):
                    raise RuntimeError("test did not release worker")
            finally:
                worker_finished.set()
        return original_key(name)

    monkeypatch.setattr(queue_utils, "natural_episode_sort_key", blocking_key)
    sort = asyncio.create_task(queue_bulk.sort_pending("natural"))
    contender_entered = asyncio.Event()

    async def contender():
        async with queue_lock, batch_lock:
            contender_entered.set()

    other = None
    try:
        await asyncio.wait_for(entered.wait(), 3)
        sort.cancel()
        other = asyncio.create_task(contender())
        for _ in range(5):
            await asyncio.sleep(0)
        if repeat:
            sort.cancel()
            for _ in range(5):
                await asyncio.sleep(0)
        assert not worker_finished.is_set()
        assert not contender_entered.is_set()
        assert not sort.done()
    finally:
        released.set()
        await asyncio.gather(sort, return_exceptions=True)
        if other is not None:
            await asyncio.wait_for(other, 3)
    assert sort.cancelled()
    assert worker_finished.is_set()
    assert contender_entered.is_set()
    assert (list(_bot.queue), list(_bot.batch_queue[2][1])) == before
    assert _bot.queue_version == initial_revision
    save.assert_not_awaited()
