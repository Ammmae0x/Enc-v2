"""Removal-only dashboard actions need mapping snapshots, not nested clones."""
import asyncio
import copy
import tracemalloc
from unittest.mock import AsyncMock

import pytest
from aiohttp import web

from bot import batch_lock, queue_lock
from bot.config import _bot
from bot.utils.db_utils import QueueWriteUnknown, SettledCancellation
from bot.web import api


@pytest.mark.parametrize("action", ["remove", "clear_idle"])
@pytest.mark.parametrize("outcome", ["success", "false", "error", "failed", "committed", "unknown", "unknown_error"])
async def test_remove_rollbacks_retain_original_metadata_and_batch_entries(monkeypatch, action, outcome):
    ids = [(2, i) for i in range(8)]
    key = ids[3]
    jobs = {qid: [f"neutral{i}.mkv", (1, None), []] for i, qid in enumerate(ids)}
    meta = {qid: {"preset": "old", "nested": {"rows": list(range(20))}} for qid in ids}
    batches = {qid: [f"batch{qid}", {0: 1, 1: 2}] for qid in ids}
    old_maps = (dict(jobs), dict(meta), dict(batches))
    old_values = copy.deepcopy(old_maps)
    monkeypatch.setattr(_bot, "queue", jobs)
    monkeypatch.setattr(_bot, "queue_meta", meta)
    monkeypatch.setattr(_bot, "batch_queue", batches)
    monkeypatch.setattr(_bot, "queue_version", 42)
    monkeypatch.setattr(api, "get_protected_qids", lambda *a, **kw: {ids[0], ids[1]})
    finalize = AsyncMock()
    monkeypatch.setattr(api, "_finalize_removed_queue_jobs", finalize)

    async def save():
        assert queue_lock.owned_by_current_task()
        assert batch_lock.owned_by_current_task()
        if outcome == "error":
            raise OSError("synthetic write failure")
        if outcome in ("failed", "committed", "unknown"):
            raise SettledCancellation(outcome)
        if outcome == "unknown_error":
            raise QueueWriteUnknown("synthetic unsettled write")
        return outcome == "success"

    monkeypatch.setattr(api, "save2db_queue_and_batches", save)
    data = dict(id=api.identity(key), revision=42, confirm=True)
    removed = [key] if action == "remove" else ids[2:]
    if outcome == "success":
        await api.queue_action(action, data)
    else:
        expected = asyncio.CancelledError if outcome in ("failed", "committed", "unknown") else web.HTTPServiceUnavailable
        with pytest.raises(expected):
            await api.queue_action(action, data)

    if outcome in ("false", "error", "failed"):
        assert list(jobs) == ids
        assert list(meta) == ids
        assert list(batches) == ids
    else:
        assert list(jobs) == [qid for qid in ids if qid not in removed]
        assert list(meta) == list(jobs)
        assert list(batches) == list(jobs)
    # Neither the action nor its persistence settlement changes nested values.
    # The locked rollback may retain the original mapping entries as QueueSnapshot does.
    for actual, old_map, old_value in zip((jobs, meta, batches), old_maps, old_values):
        for qid, value in actual.items():
            assert value is old_map[qid]
            assert value == old_value[qid]
    if outcome in ("success", "committed"):
        finalize.assert_awaited_once()
        keys, previous_meta = finalize.await_args.args
        assert keys == removed
        assert list(previous_meta) == ids
        assert all(previous_meta[qid] is old_maps[1][qid] for qid in ids)
    else:
        finalize.assert_not_awaited()


@pytest.mark.parametrize("action", ["remove", "clear_idle"])
async def test_large_nested_queue_removal_rollback_has_bounded_allocation(monkeypatch, action):
    ids = [(2, i) for i in range(1331)]
    jobs = {qid: [f"neutral{i}.mkv", (1, None), []] for i, qid in enumerate(ids)}
    meta = {
        qid: {"preset": "old", "nested": [{"rows": [i] * 24} for i in range(12)]}
        for qid in ids
    }
    batches = {qid: [f"batch{qid}", {i: 1 for i in range(128)}] for qid in ids[::10]}
    monkeypatch.setattr(_bot, "queue", jobs)
    monkeypatch.setattr(_bot, "queue_meta", meta)
    monkeypatch.setattr(_bot, "batch_queue", batches)
    monkeypatch.setattr(_bot, "queue_version", 42)
    monkeypatch.setattr(api, "get_protected_qids", lambda *a, **kw: {ids[0]})
    monkeypatch.setattr(api, "save2db_queue_and_batches", AsyncMock(return_value=False))
    tracemalloc.start()
    try:
        with pytest.raises(web.HTTPServiceUnavailable):
            await api.queue_action(action, dict(id=api.identity(ids[3]), revision=42, confirm=True))
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert list(jobs) == ids
    assert list(meta) == ids
    # The durable save itself is mocked; this measures only rollback snapshots.
    assert peak < 750_000
