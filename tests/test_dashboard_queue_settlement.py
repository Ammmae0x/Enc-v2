"""Dashboard queue state follows the settlement of a durable write."""

import asyncio
import copy
from unittest.mock import AsyncMock, Mock

import pytest
from aiohttp import web

from bot import batch_lock, queue_lock
from bot.config import _bot
from bot.utils.db_utils import QueueWriteUnknown, SettledCancellation
from bot.web import api
from bot.workers.downloaders import dl_helpers


@pytest.mark.parametrize("action", ["preset", "promote", "move", "remove", "clear_idle"])
@pytest.mark.parametrize("outcome", ["success", "false", "error", "plain_cancel", "failed",
                                     "committed", "unknown", "unknown_error"])
async def test_dashboard_queue_settlement(monkeypatch, action, outcome):
    ids = [(1, i) for i in range(4)]
    key = ids[2]
    queue = {qid: [f"neutral{i}.mkv", (1, None), []] for i, qid in enumerate(ids)}
    meta = {qid: {"preset": "old", "nested": {"value": i}} for i, qid in enumerate(ids)}
    batches = {qid: [f"batch{i}", {0: 1}] for i, qid in enumerate(ids)}
    original = copy.deepcopy((queue, meta, batches))
    monkeypatch.setattr(_bot, "queue", queue)
    monkeypatch.setattr(_bot, "queue_meta", meta)
    monkeypatch.setattr(_bot, "batch_queue", batches)
    monkeypatch.setattr(_bot, "queue_version", 42)
    monkeypatch.setattr(api, "get_protected_qids", lambda *a, **kw: {ids[0]})
    monkeypatch.setattr(api, "load_presets", lambda: {"fast": {}})
    finalize = AsyncMock()
    reconcile = Mock()
    monkeypatch.setattr(api, "_finalize_removed_queue_jobs", finalize)
    monkeypatch.setattr(dl_helpers, "reconcile_prefetch_with_queue", reconcile)
    snapshots = []

    async def save():
        assert queue_lock.owned_by_current_task()
        assert batch_lock.owned_by_current_task()
        snapshots.append(copy.deepcopy((queue, meta, batches)))
        if outcome == "error":
            raise OSError("write failed")
        if outcome == "plain_cancel":
            raise asyncio.CancelledError()
        if outcome in ("failed", "committed", "unknown"):
            raise SettledCancellation(outcome)
        if outcome == "unknown_error":
            raise QueueWriteUnknown("write outcome unknown")
        return outcome == "success"

    persist = AsyncMock(side_effect=save)
    paired = action in ("remove", "clear_idle")
    monkeypatch.setattr(api, "save2db_queue_and_batches" if paired else "save2db", persist)
    data = dict(id=api.identity(key), revision=42, preset="fast", direction="up", confirm=True)
    if outcome == "success":
        await api.queue_action(action, data)
    else:
        expected = (asyncio.CancelledError if outcome in
                    ("plain_cancel", "failed", "committed", "unknown") else web.HTTPServiceUnavailable)
        with pytest.raises(expected):
            await api.queue_action(action, data)

    assert len(snapshots) == 1
    if outcome in ("success", "committed", "unknown", "unknown_error"):
        assert (queue, meta, batches) == snapshots[0]
        assert list(queue) == list(snapshots[0][0])
        if action == "preset":
            assert meta[key]["preset"] == "fast"
        elif action in ("promote", "move"):
            assert list(queue) == [ids[0], ids[2], ids[1], ids[3]]
        elif action == "remove":
            assert key not in queue and key not in meta and key not in batches
        else:
            assert list(queue) == [ids[0]] and list(batches) == [ids[0]]
    else:
        assert (queue, meta, batches) == original
        assert list(queue) == ids
    if outcome in ("success", "committed") and paired:
        finalize.assert_awaited_once()
        assert finalize.await_args.args[0] == ([key] if action == "remove" else ids[1:])
        assert finalize.await_args.args[1] == original[1]
    else:
        finalize.assert_not_awaited()
    if outcome in ("success", "committed") and action in ("promote", "move"):
        reconcile.assert_called_once_with(queue)
    else:
        reconcile.assert_not_called()
