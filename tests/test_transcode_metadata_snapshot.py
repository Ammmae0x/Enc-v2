"""Metadata-only encoder updates retain settlement semantics without full snapshots."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from bot import queue_lock
from bot.config import _bot
from bot.utils import queue_utils
from bot.workers.auto import transcode


class TrackedMap(dict):
    def copy(self):
        self.copies += 1
        return super().copy()

    copies = 0


@pytest.mark.parametrize("initial", ["present", "missing", "null"])
@pytest.mark.parametrize("outcome", ["true", "none", "false", "error", "unknown", "cancel", "committed", "cancel_unknown"])
async def test_encoder_metadata_commit_and_rollback(monkeypatch, initial, outcome):
    keys = [(1, i) for i in range(4)]
    key = keys[1]
    jobs = TrackedMap({qid: [f"neutral{i}.mkv", (1, None), []] for i, qid in enumerate(keys)})
    metadata = TrackedMap({qid: {"size_bytes": i + 1, "nested": {"n": i}} for i, qid in enumerate(keys)})
    if initial == "missing":
        del metadata[key]
    elif initial == "null":
        metadata[key] = None
    old = metadata.get(key)
    unrelated = {qid: metadata[qid] for qid in keys if qid != key}
    monkeypatch.setattr(_bot, "queue", jobs)
    monkeypatch.setattr(_bot, "queue_meta", metadata)
    monkeypatch.setattr(_bot, "queue_version", 101)
    publishes = AsyncMock()
    monkeypatch.setattr(queue_utils.QueueSnapshot, "publish_removals", publishes)

    async def save():
        assert queue_lock.locked()
        assert metadata[key]["crf"] == 26
        if outcome in ("cancel", "committed", "cancel_unknown"):
            exc = asyncio.CancelledError()
            exc.outcome = {"cancel": "failed", "committed": "committed", "cancel_unknown": "unknown"}[outcome]
            raise exc
        if outcome in ("error", "unknown"):
            exc = RuntimeError("mock settlement")
            if outcome == "unknown":
                exc.outcome = "unknown"
            raise exc
        return {"true": True, "none": None, "false": False}[outcome]

    saver = AsyncMock(side_effect=save)
    monkeypatch.setattr(transcode, "save2db", saver)
    if outcome == "unknown":
        with pytest.raises(RuntimeError, match="mock settlement"):
            await transcode.update_metadata(key, crf=26)
    elif outcome in ("cancel", "committed", "cancel_unknown"):
        with pytest.raises(asyncio.CancelledError):
            await transcode.update_metadata(key, crf=26)
    else:
        await transcode.update_metadata(key, crf=26)

    if outcome in ("false", "error", "cancel"):
        assert (key in metadata) == (initial != "missing")
        assert metadata.get(key) is old
        assert _bot.queue_version == 102
    else:
        assert metadata[key]["crf"] == 26
        if initial == "present":
            assert metadata[key]["nested"] is old["nested"]
        assert _bot.queue_version == 101
    assert _bot.queue is jobs and list(jobs) == keys
    assert _bot.queue_meta is metadata
    assert all(metadata[k] is v for k, v in unrelated.items())
    saver.assert_awaited_once()
    assert jobs.copies == metadata.copies == 0
    publishes.assert_not_awaited()


@pytest.mark.parametrize("missing", [True, False])
async def test_metadata_noop_does_not_persist(monkeypatch, missing):
    key = (1, 1)
    monkeypatch.setattr(_bot, "queue", {} if missing else {key: ["neutral", (1, None), []]})
    monkeypatch.setattr(_bot, "queue_meta", {})
    save = AsyncMock()
    monkeypatch.setattr(transcode, "save2db", save)
    await transcode.update_metadata(key, **({"crf": 26} if missing else {}))
    save.assert_not_awaited()
    assert not _bot.queue_meta
