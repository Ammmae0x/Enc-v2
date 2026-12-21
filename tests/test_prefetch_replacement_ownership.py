"""A replacement prefetch keeps its tracking when the old task finishes cleaning up."""

import asyncio
from contextlib import asynccontextmanager, suppress

import pytest

from bot.workers.downloaders import dl_helpers


@pytest.mark.asyncio
async def test_old_prefetch_cleanup_leaves_replacement_tracking_intact(tmp_path, monkeypatch):
    qid = (1, 23)
    old_started = asyncio.Event()
    new_started = asyncio.Event()
    cleaning = asyncio.Event()
    release_cleanup = asyncio.Event()
    started_paths = []
    wait_download = asyncio.Event()
    manager = dl_helpers.PrefetchManager()
    monkeypatch.setattr(dl_helpers, "prefetch_manager", manager)
    monkeypatch.setattr(dl_helpers, "_prefetch_heartbeats", {})
    for name in ("_cache_task", "_cache_dl_path", "_cache_stage_path", "_cache_target_qid", "_cache_run_token"):
        monkeypatch.setattr(dl_helpers, name, None)

    async def download(*, file_name, **kwargs):
        started_paths.append(file_name)
        (old_started if len(started_paths) == 1 else new_started).set()
        await wait_download.wait()

    original_io = dl_helpers.file_io

    async def controlled_io(func, *args, **kwargs):
        if func is dl_helpers.s_remove:
            if started_paths and args[0] == started_paths[0]:
                cleaning.set()
                await release_cleanup.wait()
            return
        return await original_io(func, *args, **kwargs)

    @asynccontextmanager
    async def slot(**kwargs):
        yield

    monkeypatch.setattr(dl_helpers, "file_io", controlled_io)
    monkeypatch.setattr(dl_helpers, "_wait_prefetch_memory", lambda _current: asyncio.sleep(0, result=True))
    monkeypatch.setattr(dl_helpers.pyro, "download_media", download)
    monkeypatch.setattr(dl_helpers.tg_gate, "media_download_slot", slot)

    old = new = None
    try:
        old = await dl_helpers.download2(str(tmp_path / "clip.mkv"), "old", target_qid=qid)
        await asyncio.wait_for(old_started.wait(), timeout=1)
        assert dl_helpers.cancel_prefetch(qid, preserve_ready=True)
        await asyncio.wait_for(cleaning.wait(), timeout=1)

        new = await dl_helpers.download2(str(tmp_path / "clip.mkv"), "new", target_qid=qid)
        await asyncio.wait_for(new_started.wait(), timeout=1)
        new_seq = dl_helpers._prefetch_heartbeats[qid]

        release_cleanup.set()
        with pytest.raises(asyncio.CancelledError):
            await old

        assert manager.in_flight.get(qid) is new
        assert manager.stage_paths.get(qid) == started_paths[1]
        assert dl_helpers._prefetch_heartbeats.get(qid) == new_seq
    finally:
        release_cleanup.set()
        for task in (old, new):
            if task is not None:
                if not task.done():
                    task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
