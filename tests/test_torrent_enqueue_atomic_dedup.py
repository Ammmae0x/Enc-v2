"""Concurrent batch previews must not publish duplicate torrent jobs."""
import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from bot import batch_lock, queue_lock
from bot.config import _bot
from bot.workers.handlers import queue

OWNER = 123456789


@pytest.mark.asyncio
@pytest.mark.parametrize("multi", [False, True])
async def test_concurrent_batch_previews_publish_once(monkeypatch, multi):
    monkeypatch.setattr(_bot, "sqs", True)
    monkeypatch.setattr(queue, "user_is_allowed", lambda _: True)
    monkeypatch.setattr(queue, "logger", AsyncMock())
    monkeypatch.setattr(queue, "bot_is_paused", lambda: False)
    monkeypatch.setattr(queue, "release_pause_lease_now", Mock())
    monkeypatch.setattr(queue, "release_pause_lease", AsyncMock())
    monkeypatch.setattr(queue, "acquire_pause_lease", Mock(return_value="token"))
    monkeypatch.setattr(queue, "asyncio", NS(sleep=AsyncMock()))

    async def get_torrent(_):
        return NS(error=None, name="same-batch", size=123, count=2,
                  file_list=["one.mkv", "two.mkv"])

    monkeypatch.setattr(queue, "get_torrent", get_torrent)
    both_previews = asyncio.Event()
    arrivals = 0

    async def preview(event, torrent, *_args, **kwargs):
        nonlocal arrivals
        assert kwargs["defer_save"]
        assert not queue_lock.owned_by_current_task()
        arrivals += 1
        if arrivals == 2:
            both_previews.set()
        await both_previews.wait()
        return [torrent, {0: 1, 1: 1}]

    monkeypatch.setattr(queue, "batch_preview", preview)

    async def save():
        assert queue_lock.owned_by_current_task()
        assert batch_lock.owned_by_current_task()
        return True

    save_mock = AsyncMock(side_effect=save)
    monkeypatch.setattr(queue, "save2db_queue_and_batches", save_mock)
    replies = []

    async def reply(message, *_args, **_kwargs):
        assert not queue_lock.owned_by_current_task()
        assert not batch_lock.owned_by_current_task()
        replies.append(message)

    def request(i):
        first = NS(file=None, text="https://example.com/sample.torrent", id=i + 100, reply=reply)
        event = NS(sender_id=OWNER, chat_id=OWNER, id=i, reply=reply, reply_to=None,
                   is_reply=multi, reply_to_msg_id=first.id,
                   get_reply_message=AsyncMock(return_value=first))
        client = NS(get_messages=AsyncMock(return_value=first))
        return queue.enleech2(event, "-b -y " + ("1" if multi else first.text), client)

    async with asyncio.timeout(5):
        await asyncio.gather(request(1), request(2))
    assert arrivals == 2
    assert len(_bot.queue) == len(_bot.queue_meta) == len(_bot.batch_queue) == 1
    assert set(_bot.queue) == set(_bot.queue_meta) == set(_bot.batch_queue)
    save_mock.assert_awaited_once()
    assert sum("ALREADY BEEN ADDED" in message for message in replies) == 1
    queue.logger.assert_not_awaited()
