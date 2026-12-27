"""Ordering-only mutations must not clone or replace live queue metadata."""

import asyncio
import copy
from unittest.mock import AsyncMock, Mock

import pytest
from aiohttp import web

from bot.config import _bot
from bot.web import api
from bot.workers.downloaders import dl_helpers


@pytest.mark.parametrize("action", ["move", "promote"])
@pytest.mark.parametrize("outcome", ["success", "false", "error", "cancel"])
async def test_ordering_only_snapshot_preserves_metadata(monkeypatch, action, outcome):
    ids = [(1, i) for i in range(4)]
    queue = {qid: [f"neutral{i}.mkv", (1, None), []] for i, qid in enumerate(ids)}
    meta = {qid: {"nested": {"values": [i, i + 1]}} for i, qid in enumerate(ids)}
    originals = list(meta.values())
    before = copy.deepcopy(meta)
    monkeypatch.setattr(_bot, "queue", queue)
    monkeypatch.setattr(_bot, "queue_meta", meta)
    monkeypatch.setattr(_bot, "queue_version", 123)
    monkeypatch.setattr(api, "get_protected_qids", lambda *a, **kw: {ids[0]})
    reconcile = Mock()
    monkeypatch.setattr(dl_helpers, "reconcile_prefetch_with_queue", reconcile)
    save = AsyncMock(return_value=outcome == "success")
    if outcome == "error":
        save.side_effect = RuntimeError("simulated persistence failure")
    elif outcome == "cancel":
        save.side_effect = asyncio.CancelledError()
    monkeypatch.setattr(api, "save2db", save)
    actual_deepcopy = copy.deepcopy
    copies = []

    def tracked_deepcopy(value, *args, **kwargs):
        if value is meta:
            copies.append(value)
        return actual_deepcopy(value, *args, **kwargs)

    monkeypatch.setattr(api.copy, "deepcopy", tracked_deepcopy)
    data = {"id": api.identity(ids[2]), "revision": 123, "direction": "up"}
    if outcome == "success":
        await api.queue_action(action, data)
        assert list(queue) == [ids[0], ids[2], ids[1], ids[3]]
        reconcile.assert_called_once_with(queue)
    else:
        expected = asyncio.CancelledError if outcome == "cancel" else web.HTTPServiceUnavailable
        with pytest.raises(expected):
            await api.queue_action(action, data)
        assert list(queue) == ids
        reconcile.assert_not_called()
    save.assert_awaited_once()
    assert _bot.queue_meta is meta
    assert meta == before
    assert all(meta[qid] is original for qid, original in zip(ids, originals))
    assert copies == [], "unchanged metadata must not be cloned for the rollback snapshot"
