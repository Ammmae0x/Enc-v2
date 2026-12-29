from unittest.mock import AsyncMock

import pytest

from bot.config import _bot
from bot.utils import db_utils, web_subs
from bot.web import api
from bot.workers.auto import transcode
from bot.workers.handlers import queue as handlers
from bot.workers.handlers import queue_enqueue_handlers

QID = (101, 1)
OTHER = (101, 2)
ENTRY = ["example.mkv", (101, None), (None, None, ("tg",), None, (False, None))]


@pytest.mark.parametrize("policy", ["fifo", "smart_hybrid"])
async def test_missing_sidecar_is_held_and_head_can_be_repaired(monkeypatch, policy):
    monkeypatch.setattr(_bot, "queue", {QID: ENTRY, OTHER: ENTRY})
    monkeypatch.setattr(_bot, "queue_meta", {QID: {
        "web_subtitle": f"{web_subs.ROOT}/{'a' * 32}.srt", "subtitle_mode": "hardsub",
    }})
    monkeypatch.setattr(_bot, "queue_scheduler", policy)
    monkeypatch.setattr(_bot, "draining", False)
    monkeypatch.setattr(_bot, "paused", [])
    monkeypatch.setattr(_bot, "queue_version", 10)
    monkeypatch.setattr(db_utils, "unhydrated_queue_stores", tuple)
    monkeypatch.setattr(db_utils, "queue_write_pending", lambda: False)
    assert transcode.get_next_processable_job(_bot.queue, claim=True)[0] == OTHER
    meta = _bot.queue_meta[QID]
    assert meta["subtitle_missing"] is True
    assert web_subs.retry_metadata(meta)["subtitle_mode"] == "hardsub"
    assert api.pending_key(api.identity(QID), 11, allow_subtitle_recovery=True) == QID
    with pytest.raises(api.web.HTTPConflict):
        api.pending_key(api.identity(QID), 11)


async def test_intake_sheds_load_at_fixed_capacity(monkeypatch):
    from asyncio import Event

    started, release = Event(), Event()

    async def consume(message):
        if message == "first":
            started.set()
            await release.wait()

    monkeypatch.setattr(handlers, "_pencode_queues", {})
    monkeypatch.setattr(handlers, "_pencode_workers", {})
    monkeypatch.setattr(handlers, "pencode", AsyncMock(side_effect=consume))
    assert handlers.enqueue_pencode_message("first")
    await started.wait()
    for value in range(queue_enqueue_handlers.PENCODE_PENDING_LIMIT):
        assert handlers.enqueue_pencode_message(value)
    assert not handlers.enqueue_pencode_message("overflow")
    worker, = handlers._pencode_workers.values()
    pending, = handlers._pencode_queues.values()
    release.set()
    await pending.join()
    worker.cancel()
    await worker
    assert handlers.pencode.await_count == queue_enqueue_handlers.PENCODE_PENDING_LIMIT + 1


async def test_conditional_poll_reuses_token_and_invalidates(monkeypatch):
    monkeypatch.setattr(_bot, "queue", {QID: ENTRY})
    monkeypatch.setattr(_bot, "queue_meta", {})
    monkeypatch.setattr(_bot, "queue_version", 10)
    monkeypatch.setattr(api, "list_preset_names", list)
    monkeypatch.setattr(api, "dashboard_ready_sizes", dict)
    api._queue_page_cache.clear()
    project = api._queue_window
    calls = []

    def count(*args):
        calls.append(1)
        return project(*args)

    monkeypatch.setattr(api, "_queue_window", count)
    initial = await api.snapshot("/api/queue", {"page": "1"})
    query = {"page": "1", "since": initial["snapshot_token"]}
    assert (await api.snapshot("/api/queue", query))["unchanged"]
    assert len(calls) == 1
    _bot.queue_meta[QID] = {"subtitle_missing": True}
    _bot.queue_version += 1
    fresh = await api.snapshot("/api/queue", query)
    assert fresh["items"][0]["stage"] == "needs_subtitle"
    assert fresh["recovery_counts"]["needs_subtitle"] == 1
    assert len(calls) == 2


async def test_reattach_clears_hold_after_queue_write(monkeypatch, tmp_path):
    from bot.web.intake_uploads import attach_subtitle

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(_bot, "queue", {QID: ENTRY})
    original = {"web_subtitle": f"{web_subs.ROOT}/{'a' * 32}.srt",
                "subtitle_mode": "hardsub", "subtitle_missing": True}
    monkeypatch.setattr(_bot, "queue_meta", {QID: original})
    monkeypatch.setattr(_bot, "queue_version", 10)
    monkeypatch.setattr(_bot, "paused", [])
    monkeypatch.setattr(api, "save2db", AsyncMock(return_value=True))
    data = b"1\n00:00:00,000 --> 00:00:01,000\nHello\n"
    result = await attach_subtitle(
        {"job_id": api.identity(QID), "revision": 10, "mode": "hardsub"}, ".srt", data
    )
    assert result["ok"]
    assert _bot.queue_meta[QID]["subtitle_mode"] == "hardsub"
    assert "subtitle_missing" not in _bot.queue_meta[QID]
    assert not web_subs.missing(_bot.queue_meta[QID])
