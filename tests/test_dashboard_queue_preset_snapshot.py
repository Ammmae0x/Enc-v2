"""Single-item preset operations need only the selected metadata rollback row."""

import asyncio
import copy
from unittest.mock import AsyncMock

import pytest
from aiohttp import web

from bot import queue_lock, batch_lock
from bot.config import _bot
from bot.web import api


@pytest.mark.parametrize("preset", ["fast", ""])
@pytest.mark.parametrize("initial", ["present", "missing", "null"])
@pytest.mark.parametrize("outcome", ["success", "false", "error", "cancel"])
async def test_preset_scoped_snapshot_and_rollback(monkeypatch, preset, initial, outcome):
    ids = [(1, i) for i in range(4)]
    key = ids[2]
    queue = {qid: [f"neutral{i}.mkv", (1, None), []] for i, qid in enumerate(ids)}
    meta = {qid: {"nested": {"values": [i, i + 1]}} for i, qid in enumerate(ids)}
    if initial == "present":
        meta[key].update(preset="old", explicit_fields=["spoiler", "preset"])
    elif initial == "missing":
        del meta[key]
    else:
        meta[key] = None
    before = copy.deepcopy(meta)
    originals = {qid: value for qid, value in meta.items() if qid != key}
    monkeypatch.setattr(_bot, "queue", queue)
    monkeypatch.setattr(_bot, "queue_meta", meta)
    monkeypatch.setattr(_bot, "queue_version", 42)
    monkeypatch.setattr(api, "get_protected_qids", lambda *a, **kw: {ids[0]})
    monkeypatch.setattr(api, "load_presets", lambda: {"fast": {}})
    calls = []

    async def persist():
        assert queue_lock.locked() and batch_lock.locked()
        assert list(queue) == ids
        calls.append(True)
        if preset:
            assert meta[key]["preset"] == "fast"
            assert "preset" in meta[key]["explicit_fields"]
        elif initial == "present":
            assert "preset" not in meta[key]
            assert meta[key]["explicit_fields"] == ["spoiler"]
        if outcome == "error":
            raise RuntimeError("simulated failure")
        if outcome == "cancel":
            raise asyncio.CancelledError()
        return outcome == "success"

    save = AsyncMock(side_effect=persist)
    monkeypatch.setattr(api, "save2db", save)
    real_deepcopy = copy.deepcopy
    whole_copies = []

    def tracked(value, *a, **kw):
        if value is meta:
            whole_copies.append(value)
        return real_deepcopy(value, *a, **kw)

    monkeypatch.setattr(api.copy, "deepcopy", tracked)
    data = {"id": api.identity(key), "revision": 42, "preset": preset}
    if outcome == "success":
        await api.queue_action("preset", data)
        if preset:
            assert meta[key]["preset"] == "fast"
        elif initial == "present":
            assert "preset" not in meta[key]
        else:
            assert (key in meta) == (initial == "null")
    else:
        expected = asyncio.CancelledError if outcome == "cancel" else web.HTTPServiceUnavailable
        with pytest.raises(expected):
            await api.queue_action("preset", data)
        assert meta == before
        assert _bot.queue_version > 42
    assert list(queue) == ids
    assert _bot.queue is queue
    assert _bot.queue_meta is meta
    assert all(meta[qid] is value for qid, value in originals.items())
    assert calls == [True]
    assert whole_copies == [], "unrelated metadata must not be deep-copied"
