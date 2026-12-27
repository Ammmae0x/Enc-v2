"""A cancelled response must not undo post-commit queue bookkeeping."""
import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from bot.config import _bot
from bot.utils import queue_query, web_subs
from bot.web import api
from bot.workers.auto import transcode
from bot.workers.downloaders import dl_helpers
from bot.workers.handlers import queue


@pytest.fixture
def removal(monkeypatch):
    keys = [(91, i) for i in range(1, 4)]
    jobs = {
        key: [f"job-{key[1]}.mkv", (1, None), ("", "", ("tg", "None"), None, (True, None))]
        for key in keys
    }
    monkeypatch.setattr(_bot, "queue", jobs)
    monkeypatch.setattr(_bot, "queue_meta", {key: {"file_unique_id": f"uid-{key[1]}"} for key in keys})
    monkeypatch.setattr(_bot, "batch_queue", {})
    monkeypatch.setattr(_bot, "job_map_overrides", {key: {"video": 1} for key in keys})
    monkeypatch.setattr(_bot, "paused", [])
    monkeypatch.setattr(api.job_control, "active", None)
    monkeypatch.setattr(queue, "_active_queue_uids", {f"uid-{key[1]}": key for key in keys})
    monkeypatch.setattr(transcode, "_job_attempts", {key: 2 for key in keys})
    monkeypatch.setattr(dl_helpers, "cancel_prefetch", Mock())
    monkeypatch.setattr(queue_query, "record_completed_qid", Mock())
    monkeypatch.setattr(api, "save2db_queue_and_batches", AsyncMock(return_value=True))
    return keys


@pytest.mark.parametrize("action", ["remove", "clear_idle"])
async def test_cancel_after_queue_commit_still_finalizes_removed_job_state(monkeypatch, removal, action):
    protected, first, second = removal
    _bot.queue_meta[first]["web_subtitle"] = "temp/web_subs/" + "a"*32 + ".srt"
    entered = asyncio.Event()
    released = asyncio.Event()

    async def blocked_cleanup(*args, **kwargs):
        entered.set()
        await released.wait()

    monkeypatch.setattr(api.asyncio, "to_thread", blocked_cleanup)
    data = {"revision": _bot.queue_version, "confirm": True, "id": api.identity(first)}
    task = asyncio.create_task(api.queue_action(action, data))
    await asyncio.wait_for(entered.wait(), timeout=2)
    task.cancel()
    try:
        await asyncio.sleep(0)
        assert not task.done(), "cleanup must settle before cancellation returns"
    finally:
        released.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    api.save2db_queue_and_batches.assert_awaited_once()
    removed = [first, second] if action == "clear_idle" else [first]
    for key in removed:
        assert key not in _bot.queue and key not in _bot.queue_meta
        assert key not in _bot.job_map_overrides and key not in transcode._job_attempts
        assert f"uid-{key[1]}" not in queue._active_queue_uids
    assert protected in _bot.queue
    assert queue._active_queue_uids["uid-1"] == protected


async def test_clear_idle_skips_thread_work_when_no_owned_subtitle_exists(monkeypatch, removal):
    to_thread = AsyncMock()
    monkeypatch.setattr(api.asyncio, "to_thread", to_thread)
    result = await api.queue_action("clear_idle", {"revision": _bot.queue_version, "confirm": True})
    assert result == {"ok": True, "removed": 2}
    to_thread.assert_not_awaited()


async def test_clear_idle_batches_owned_subtitle_discards(monkeypatch, removal):
    for idx, key in enumerate(removal[1:]):
        _bot.queue_meta[key]["web_subtitle"] = "temp/web_subs/" + str(idx)*32 + ".srt"
    discard = Mock()
    monkeypatch.setattr(web_subs, "discard", discard)
    original = asyncio.to_thread
    to_thread = AsyncMock(wraps=original)
    monkeypatch.setattr(api.asyncio, "to_thread", to_thread)
    await api.queue_action("clear_idle", {"revision": _bot.queue_version, "confirm": True})
    to_thread.assert_awaited_once()
    assert discard.call_count == 2
