"""Committed subtitle cleanup cannot outlive the queue mutation that owns it."""
import asyncio
import threading
from pathlib import Path
from unittest.mock import Mock

import pytest

from bot import batch_lock, queue_lock
from bot.config import _bot
from bot.utils import backup_utils, queue_utils, web_subs
from bot.web import api
from bot.workers.handlers import queue


@pytest.mark.parametrize("entrypoint", ["snapshot", "dashboard"])
@pytest.mark.parametrize("cancellations", [1, 2])
@pytest.mark.parametrize("embedded", [False, True])
async def test_cancelled_committed_cleanup_precedes_restore_of_legacy_subtitle(
    monkeypatch, tmp_path, entrypoint, cancellations, embedded,
):
    monkeypatch.chdir(tmp_path)
    source = "temp/web_subs/" + "a" * 32 + ".srt"
    web_subs.store(source, b"1\n00:00:00,000 --> 00:00:01,000\nNeutral test\n")
    key = (1, 2)
    old_meta = {"web_subtitle": source, "subtitle_mode": "softsub"}
    monkeypatch.setattr(_bot, "queue", {key: ["neutral.mkv", (1, None), []]})
    monkeypatch.setattr(_bot, "queue_meta", {key: old_meta})
    monkeypatch.setattr(queue, "_cleanup_cleared_job_state", Mock())
    monkeypatch.setattr(queue, "sync_active_queue_uids", Mock())

    entered = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    restore_entered = asyncio.Event()
    original_discard = web_subs.discard

    def blocked_discard(meta):
        entered.set()
        try:
            if not release.wait(5):
                raise AssertionError("test did not release cleanup worker")
            original_discard(meta)
        finally:
            finished.set()

    monkeypatch.setattr(web_subs, "discard", blocked_discard)

    async def committed_remove():
        async with queue_lock, batch_lock:
            snap = queue_utils.QueueSnapshot()
            _bot.queue.pop(key)
            _bot.queue_meta.pop(key)
            if entrypoint == "snapshot":
                await snap.discard_removed_subtitles({key})
            else:
                await api._finalize_removed_queue_jobs([key], {key: old_meta})

    restored = dict(old_meta)
    restored_bytes = b"1\n00:00:00,000 --> 00:00:01,000\nRestored neutral test\n"

    async def competing_restore():
        async with queue_lock, batch_lock:
            # Legacy backup can reference an existing owned subtitle without
            # embedded bytes. It must not adopt a path about to be unlinked.
            backup_utils._restore_subtitles(
                {(1, 3): restored}, {source: restored_bytes} if embedded else {}, [], [], set(),
            )
            restore_entered.set()

    first = asyncio.create_task(committed_remove())
    second = None
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        for _ in range(cancellations):
            first.cancel()
            await asyncio.sleep(0)
        second = asyncio.create_task(competing_restore())
        for _ in range(5):
            await asyncio.sleep(0)
        lock_released_early = restore_entered.is_set()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(first, 3)
        await asyncio.wait_for(second, 3)
        assert await asyncio.to_thread(finished.wait, 3)
        if embedded:
            assert restored["web_subtitle"] == source
            assert restored["subtitle_mode"] == "softsub"
            assert Path(source).read_bytes() == restored_bytes
        else:
            assert not Path(source).exists()
            assert "web_subtitle" not in restored, "restored job adopted a soon-to-be-deleted subtitle"
            assert "subtitle_mode" not in restored
        assert not lock_released_early
    finally:
        release.set()
        await asyncio.gather(first, *([second] if second is not None else []), return_exceptions=True)
        await asyncio.to_thread(finished.wait, 3)
