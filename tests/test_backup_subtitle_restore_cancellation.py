"""The queue owner must outlive its staged subtitle writes and rollback deletions."""
import asyncio
import base64
import threading
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from bot import batch_lock, queue_lock
from bot.config import _bot
from bot.utils import backup_utils, db_utils

NEW = (1, 2)
OLD = (1, 1)
SUBTITLE = "temp/web_subs/" + "a" * 32 + ".srt"
DATA = b"1\n00:00:00,000 --> 00:00:01,000\nNeutral speech\n"


def _entry(name):
    return [name, (1, None), ("", "", ("tg", "None"), None, (False, None))]


@pytest.fixture
def staged_restore(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    prior = {OLD: _entry("old.mkv")}
    monkeypatch.setattr(_bot, "queue", dict(prior))
    monkeypatch.setattr(_bot, "queue_meta", {OLD: {"preset": "old"}})
    monkeypatch.setattr(_bot, "batch_queue", {})
    payload = {
        "version": 1,
        "queue": [{"queue_id": list(NEW), "queue_id_is_tuple": True, "entry": _entry("new.mkv")}],
        "queue_meta": [
            {"queue_id": list(NEW), "queue_id_is_tuple": True,
             "meta": {"web_subtitle": SUBTITLE, "subtitle_mode": "softsub"}},
        ],
        "web_subtitles": {SUBTITLE: base64.b64encode(DATA).decode()},
    }
    return prior, payload


@pytest.mark.parametrize("stage,cancellations", [("write", 1), ("write", 2), ("write", 3), ("rollback", 1), ("rollback", 2)])
async def test_restore_holds_queue_ownership_until_workers_settle(
    monkeypatch, staged_restore, stage, cancellations,
):
    prior, payload = staged_restore
    entered = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    competing = asyncio.Event()
    observed = []
    worker_name = "_restore_subtitles" if stage == "write" else "_remove_created"
    real_worker = getattr(backup_utils, worker_name)
    save = AsyncMock(return_value=False)
    monkeypatch.setattr(db_utils, "save2db", save)

    def blocked_worker(*args):
        entered.set()
        try:
            if not release.wait(5):
                raise AssertionError("test did not release worker")
            return real_worker(*args)
        finally:
            finished.set()

    monkeypatch.setattr(backup_utils, worker_name, blocked_worker)

    async def competitor():
        async with queue_lock, batch_lock:
            observed.append((dict(_bot.queue), dict(_bot.queue_meta), Path(SUBTITLE).exists(), finished.is_set()))
            competing.set()

    restore = asyncio.create_task(backup_utils.restore_backup_payload(payload))
    other = None
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        for _ in range(cancellations):
            restore.cancel()
            await asyncio.sleep(0)
        other = asyncio.create_task(competitor())
        for _ in range(5):
            await asyncio.sleep(0)
        early = competing.is_set()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(restore, 3)
        await asyncio.wait_for(other, 3)
        assert await asyncio.to_thread(finished.wait, 3)
        assert observed == [(prior, {OLD: {"preset": "old"}}, False, True)]
        assert not early
        assert not Path(SUBTITLE).exists()
        assert _bot.queue == prior
        assert _bot.queue_meta == {OLD: {"preset": "old"}}
        assert save.await_count == (1 if stage == "rollback" else 0)
    finally:
        release.set()
        await asyncio.gather(restore, *([other] if other is not None else []), return_exceptions=True)
        await asyncio.to_thread(finished.wait, 3)


async def test_successful_restore_preserves_neutral_subtitle(monkeypatch, staged_restore):
    prior, payload = staged_restore
    save = AsyncMock(return_value=True)
    monkeypatch.setattr(db_utils, "save2db", save)
    result = await backup_utils.restore_backup_payload(payload)
    assert result["queue_added"] == 1
    assert dict(_bot.queue) == {**prior, NEW: _entry("new.mkv")}
    assert _bot.queue_meta[NEW] == {"web_subtitle": SUBTITLE, "subtitle_mode": "softsub"}
    assert Path(SUBTITLE).read_bytes() == DATA
    save.assert_awaited_once()


async def test_failed_writer_rolls_back_staged_queue_and_subtitle(monkeypatch, staged_restore):
    prior, payload = staged_restore
    save = AsyncMock(return_value=True)
    monkeypatch.setattr(db_utils, "save2db", save)
    real_worker = backup_utils._restore_subtitles

    def failed_after_write(*args):
        real_worker(*args)
        assert Path(SUBTITLE).exists()
        raise OSError("synthetic failure after staging")

    monkeypatch.setattr(backup_utils, "_restore_subtitles", failed_after_write)
    with pytest.raises(OSError, match="synthetic failure"):
        await backup_utils.restore_backup_payload(payload)
    assert dict(_bot.queue) == prior
    assert _bot.queue_meta == {OLD: {"preset": "old"}}
    assert not Path(SUBTITLE).exists()
    save.assert_not_awaited()


@pytest.mark.parametrize("cancellations", [0, 1, 2, 3])
async def test_committed_replace_finishes_obsolete_subtitle_cleanup(
    monkeypatch, staged_restore, cancellations,
):
    from bot.utils import web_subs
    from bot.workers.auto import transcode
    from bot.workers.downloaders import dl_helpers

    _, payload = staged_restore
    stale_paths = ["temp/web_subs/" + c * 32 + ".srt" for c in ("b", "c")]
    kept = "temp/web_subs/" + "d" * 32 + ".srt"
    for path in (*stale_paths, kept):
        web_subs.store(path, DATA)
    active = (1, 4)
    second = (1, 3)
    monkeypatch.setattr(transcode.einfo, "queue_id", active)
    _bot.queue.update({second: _entry("second.mkv"), active: _entry("active.mkv")})
    _bot.queue_meta.update({
        OLD: {"web_subtitle": stale_paths[0]},
        second: {"web_subtitle": stale_paths[1]},
        active: {"web_subtitle": kept, "subtitle_mode": "softsub"},
    })
    save = AsyncMock(return_value=True)
    monkeypatch.setattr(db_utils, "save2db", save)
    prefetch_calls = []
    monkeypatch.setattr(dl_helpers, "cancel_prefetch", lambda **kwargs: prefetch_calls.append(kwargs))
    entered = threading.Event()
    released = threading.Event()
    discard_finished = threading.Event()
    removed = []
    real_discard = web_subs.discard

    def gated_discard(meta):
        entered.set()
        if not released.wait(5):
            raise AssertionError("discard was not released")
        try:
            real_discard(meta)
            removed.append(meta["web_subtitle"])
        finally:
            discard_finished.set()

    monkeypatch.setattr(web_subs, "discard", gated_discard)
    observed = []

    async def competitor():
        async with queue_lock, batch_lock:
            observed.append(([Path(p).exists() for p in stale_paths], list(removed)))

    restore = asyncio.create_task(backup_utils.restore_backup_payload(payload, mode="replace"))
    other = None
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        for _ in range(cancellations):
            restore.cancel()
            await asyncio.sleep(0)
        other = asyncio.create_task(competitor())
        for _ in range(5):
            await asyncio.sleep(0)
        early = bool(observed)
        released.set()
        if cancellations:
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(restore, 3)
        else:
            await asyncio.wait_for(restore, 3)
        await asyncio.wait_for(other, 3)
        assert not early
        assert observed == [([False, False], stale_paths)]
        assert list(_bot.queue) == [active, NEW]
        assert Path(kept).read_bytes() == DATA
        assert Path(SUBTITLE).read_bytes() == DATA
        assert any(call.get("target_qid") == OLD for call in prefetch_calls)
        assert not any(call.get("target_qid") == active for call in prefetch_calls)
        save.assert_awaited_once()
    finally:
        released.set()
        await asyncio.gather(restore, *([other] if other is not None else []), return_exceptions=True)
        assert await asyncio.to_thread(discard_finished.wait, 3)


@pytest.mark.parametrize("mode", ["merge", "replace"])
async def test_backup_preview_does_not_copy_unused_rollback_state(monkeypatch, staged_restore, mode):
    from bot.workers.auto import transcode
    from bot.workers.handlers import queue

    prior, payload = staged_restore
    copies = []

    class TrackedDict(dict):
        def __deepcopy__(self, memo):
            copies.append(self)
            return dict(self)

    meta = TrackedDict(preset="old", extra={"nested": ["neutral"]})
    failed = TrackedDict(queue_id=OLD, reason="test")
    override = TrackedDict(audio=[0, 1])
    monkeypatch.setattr(_bot, "queue_meta", {OLD: meta})
    monkeypatch.setattr(_bot, "failed_jobs", [failed])
    monkeypatch.setattr(_bot, "job_map_overrides", {"1:1": override})
    monkeypatch.setattr(transcode, "_job_attempts", {OLD: 3})
    monkeypatch.setattr(queue.einfo, "queue_id", None)
    save = AsyncMock(return_value=True)
    monkeypatch.setattr(db_utils, "save2db", save)

    preview = await backup_utils.restore_backup_payload(payload, mode=mode, dry_run=True)

    assert preview["queue"] == {
        "added": 1, "replaced": 0, "skipped": 0, "removed": int(mode == "replace"),
    }
    assert _bot.queue == prior
    assert _bot.queue_meta[OLD] is meta
    assert _bot.failed_jobs[0] is failed
    assert _bot.job_map_overrides["1:1"] is override
    assert transcode._job_attempts == {OLD: 3}
    assert not Path(SUBTITLE).exists()
    save.assert_not_awaited()
    assert copies == []
