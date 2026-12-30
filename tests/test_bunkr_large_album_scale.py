import asyncio
from unittest.mock import AsyncMock

import pytest

from bot.workers.handlers import queue_enqueue_collection as collection


@pytest.mark.asyncio
async def test_collection_commits_bounded_batches(monkeypatch):
    commit = AsyncMock(side_effect=lambda items, **kwargs: (len(items), 0, True))
    progress = AsyncMock()
    monkeypatch.setattr(collection, "_enqueue_yt_collection_batch", commit)
    result = await collection._enqueue_yt_collection_items(
        [{} for _ in range(1201)], chat_id=1, user_id=2, base_msg_id=3,
        options={}, on_progress=progress,
    )
    assert result == (1201, 0, True)
    assert [len(call.args[0]) for call in commit.await_args_list] == [500, 500, 201]
    assert progress.await_args_list[-1].args == (1201, 0, 1201, 1201)


@pytest.mark.asyncio
async def test_collection_failure_preserves_committed_batch_count(monkeypatch):
    commit = AsyncMock(side_effect=[(500, 0, True), (0, 0, False)])
    monkeypatch.setattr(collection, "_enqueue_yt_collection_batch", commit)
    result = await collection._enqueue_yt_collection_items(
        [{} for _ in range(1200)], chat_id=1, user_id=2, base_msg_id=3, options={}
    )
    assert result == (500, 0, False)
    assert commit.await_count == 2


@pytest.mark.asyncio
async def test_collection_cancellation_stops_following_batches(monkeypatch):
    commit = AsyncMock(side_effect=lambda items, **kwargs: (len(items), 0, True))
    monkeypatch.setattr(collection, "_enqueue_yt_collection_batch", commit)

    async def cancel_after_first(*args):
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await collection._enqueue_yt_collection_items(
            [{} for _ in range(1200)], chat_id=1, user_id=2, base_msg_id=3,
            options={}, on_progress=cancel_after_first,
        )
    assert commit.await_count == 1
