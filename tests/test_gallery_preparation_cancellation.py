"""Gallery owns its temporary files during preparation, not just upload."""
import asyncio
import threading
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from bot.workers.uploaders import gallery


@pytest.mark.parametrize("cancel_count", [1, 3])
async def test_gallery_drains_thumbnail_writer_before_cleanup(monkeypatch, tmp_path, cancel_count):
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    release, finished = threading.Event(), threading.Event()
    shot = tmp_path / "shot.jpg"
    shot.write_bytes(b"neutral frame")
    unrelated = tmp_path / "keep.txt"
    unrelated.write_text("keep")
    observed = []

    def prepare(src, dst, **kwargs):
        try:
            loop.call_soon_threadsafe(started.set)
            assert release.wait(5)
            observed.append(Path(src).is_file())
            Path(dst).write_bytes(b"neutral normalized frame")
            return dst
        finally:
            finished.set()

    send = AsyncMock()
    monkeypatch.setattr(gallery, "get_hd_photo_mode", lambda: "hd")
    monkeypatch.setattr(gallery, "prepare_hd_photo", prepare)
    monkeypatch.setattr(gallery.tg_gate, "execute_media_group", send)
    task = asyncio.create_task(gallery.upload_screenshot_gallery(123, [(0.1, str(shot))]))
    try:
        await asyncio.wait_for(started.wait(), 3)
        for _ in range(cancel_count):
            task.cancel()
            await asyncio.sleep(0.05)
        assert not task.done(), "gallery released its owner while the writer was active"
        assert shot.is_file()
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert await asyncio.to_thread(finished.wait, 3)
    assert observed == [True]
    assert not shot.exists()
    assert unrelated.read_text() == "keep"
    send.assert_not_awaited()


async def test_gallery_cleans_files_if_cancelled_during_initial_validation(monkeypatch, tmp_path):
    shot = tmp_path / "shot.jpg"
    shot.write_bytes(b"neutral frame")
    started = asyncio.Event()

    async def blocked_stat(*args, **kwargs):
        started.set()
        await asyncio.Future()

    monkeypatch.setattr(gallery, "file_io", blocked_stat)
    monkeypatch.setattr(gallery, "get_hd_photo_mode", lambda: "hd")
    task = asyncio.create_task(gallery.upload_screenshot_gallery(123, [(0.1, str(shot))]))
    await asyncio.wait_for(started.wait(), 3)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not shot.exists()
