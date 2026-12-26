"""Stage 3 must settle users of job files and release completed contexts."""

import asyncio
import weakref

import pytest

from bot.utils import webhook_utils
from bot.workers.auto.pipeline import UploadJobContext, UploadPipelineManager, run_post_tasks


async def test_idle_worker_releases_each_completed_context(monkeypatch):
    monkeypatch.setattr(webhook_utils, "emit", lambda *args: None)
    manager = UploadPipelineManager()
    before = asyncio.all_tasks()

    async def process(ctx):
        assert manager.active_context is ctx

    manager._custom_processor = process
    try:
        for index in range(300):
            ctx = UploadJobContext(index, 1, 1, 1, "id", "test", "test", "out", message=bytearray(4096))
            ref = weakref.ref(ctx)
            await manager.enqueue(ctx)
            del ctx
            await manager.wait_until_idle()
            assert not manager.in_flight_qids
            assert ref() is None
    finally:
        await manager.shutdown()
    assert asyncio.all_tasks() == before


async def test_post_failure_settles_sibling_before_shared_files_are_removed():
    started = asyncio.Event()
    finished = asyncio.Event()
    workers = []

    async def sibling():
        workers.append(asyncio.current_task())
        started.set()
        try:
            await asyncio.Future()
        finally:
            await asyncio.sleep(0)
            finished.set()

    async def fail():
        await started.wait()
        raise OSError("frame unavailable")

    try:
        with pytest.raises(OSError, match="frame unavailable"):
            await run_post_tasks([sibling, fail], serial=False)
        assert finished.is_set()
    finally:
        for task in workers:
            task.cancel()
        await asyncio.gather(*workers, return_exceptions=True)


def test_missing_album_releases_reverse_index_without_touching_active_album(tmp_path, monkeypatch):
    from bot.utils import screenshot_utils as shots

    monkeypatch.setattr(shots, "_OWNED_ALBUMS", {})
    monkeypatch.setattr(shots, "_OWNED_FILE_TO_DIR", {})
    active = tmp_path / "active"
    active.mkdir()
    frame = active / "frame.jpg"
    frame.write_bytes(b"active")
    owner = shots._register_owned_album(str(active))
    shots._register_owned_file(owner, str(frame))
    for i in range(300):
        folder = tmp_path / f"pool_{i}"
        folder.mkdir()
        key = shots._register_owned_album(str(folder))
        shots._register_owned_file(key, str(folder / "a.jpg"))
        shots._register_owned_file(key, str(folder / "b.jpg"))
        folder.rmdir()
        shots.cleanup_screenshots([], owned_dir=str(folder))
    assert shots._OWNED_ALBUMS == {owner: {shots._canon_path(frame)}}
    assert shots._OWNED_FILE_TO_DIR == {shots._canon_path(frame): owner}
    assert frame.read_bytes() == b"active"
