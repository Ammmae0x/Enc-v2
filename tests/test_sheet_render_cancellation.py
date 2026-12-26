"""A cancelled sheet must not release its frame pool while the renderer is running."""

import asyncio
import threading
from pathlib import Path

import pytest

from bot.utils import sheet_utils


@pytest.mark.parametrize("borrowed", [False, True])
@pytest.mark.parametrize("cancel_count", [1, 3])
async def test_sheet_waits_for_renderer_before_cancellation_cleanup(monkeypatch, tmp_path, borrowed, cancel_count):
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    release, finished = threading.Event(), threading.Event()
    frame_paths = []
    worker_results = []
    borrowed_path = tmp_path / "borrowed.jpg"
    if borrowed:
        borrowed_path.write_bytes(b"neutral borrowed frame")

    async def extract(**kwargs):
        assert not borrowed
        frame = Path(kwargs["work_dir"]) / "frame.jpg"
        frame.write_bytes(b"neutral frame")
        return [(0.2, str(frame))]

    def render(items, out_path, **kwargs):
        try:
            frame_paths.extend(Path(path) for _, path in items)
            loop.call_soon_threadsafe(started.set)
            assert release.wait(5)
            worker_results.append(all(path.is_file() for path in frame_paths))
            Path(out_path).write_bytes(b"neutral rendered sheet")
            return out_path
        finally:
            finished.set()

    monkeypatch.setattr(sheet_utils, "generate_screenshots", extract)
    monkeypatch.setattr(sheet_utils, "render_contact_sheet", render)
    work_dir = tmp_path / "sheet"
    cleaned = asyncio.Event()

    async def generate():
        try:
            return await sheet_utils.generate_contact_sheet(
                "neutral.mp4", str(work_dir), sheet_utils.SheetOptions(rows=2, cols=2),
                prefetched_meta={"duration": 0.4, "width": 128, "height": 96},
                prefetched_frames=[(0.2, str(borrowed_path))] if borrowed else None,
            )
        finally:
            cleaned.set()

    task = asyncio.create_task(generate())
    try:
        await asyncio.wait_for(started.wait(), 3)
        for _ in range(cancel_count):
            task.cancel()
            await asyncio.sleep(0.05)
        assert not cleaned.is_set(), "the sheet released its owner before rendering stopped"
        assert all(path.is_file() for path in frame_paths)
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert await asyncio.to_thread(finished.wait, 3)
    assert cleaned.is_set()
    assert worker_results == [True]
    if borrowed:
        assert borrowed_path.read_bytes() == b"neutral borrowed frame"
    else:
        assert all(not path.exists() for path in frame_paths)
        assert not list(work_dir.glob("frames_*"))
