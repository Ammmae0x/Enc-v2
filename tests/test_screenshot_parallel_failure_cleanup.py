"""A failed local gallery worker must not leave siblings running during cleanup."""
import asyncio
from pathlib import Path

import pytest

from bot.config import _bot
from bot.utils import screenshot_utils


@pytest.mark.asyncio
async def test_primary_failure_joins_sibling_and_preserves_prior_gallery(monkeypatch, tmp_path):
    source = tmp_path / "fixture.mkv"
    source.touch()
    folder = tmp_path / "gallery"
    folder.mkdir()
    prior = folder / "prior.jpg"
    prior.write_bytes(b"keep")
    monkeypatch.setattr(_bot, "chapter_skip_frames", False)
    monkeypatch.setattr(screenshot_utils, "_helper_screenshot_threads_and_conc", lambda: (1, 2))
    sibling_started = asyncio.Event()
    sibling_cancelled = asyncio.Event()
    release = asyncio.Event()
    sibling_finished = asyncio.Event()

    async def frame(_extract, timestamp, _duration, output):
        if timestamp < 5:
            await sibling_started.wait()
            raise OSError("synthetic primary failure")
        Path(output).write_bytes(b"temporary frame")
        sibling_started.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            sibling_cancelled.set()
            await release.wait()
            raise
        finally:
            sibling_finished.set()
        return True, timestamp

    monkeypatch.setattr(screenshot_utils, "select_frame", frame)
    task = asyncio.create_task(screenshot_utils.generate_screenshots(
        str(source), count=2, duration=10, work_dir=str(folder), overlay_timestamps=False,
    ))
    try:
        await asyncio.wait_for(sibling_started.wait(), 1)
        # A failed sibling must cancel, then await the running sibling before
        # any cleanup can remove its destination. The original exception wins.
        await asyncio.wait_for(sibling_cancelled.wait(), 1)
        assert not task.done()
        assert len(list(folder.iterdir())) == 2
    finally:
        release.set()
        with pytest.raises(OSError, match="synthetic primary failure"):
            await task
        await asyncio.wait_for(sibling_finished.wait(), 1)
    assert list(folder.iterdir()) == [prior]
    assert prior.read_bytes() == b"keep"


@pytest.mark.asyncio
async def test_cancelled_local_gallery_joins_workers_and_cleans_planned_files(monkeypatch, tmp_path):
    source = tmp_path / "fixture.mkv"
    source.touch()
    folder = tmp_path / "gallery"
    folder.mkdir()
    prior = folder / "prior.jpg"
    prior.write_bytes(b"keep")
    monkeypatch.setattr(_bot, "chapter_skip_frames", False)
    monkeypatch.setattr(screenshot_utils, "_helper_screenshot_threads_and_conc", lambda: (1, 2))
    started = asyncio.Event()
    release = asyncio.Event()
    worker_count = 0
    finished = []

    async def frame(_extract, timestamp, _duration, output):
        nonlocal worker_count
        Path(output).write_bytes(b"temporary frame")
        worker_count += 1
        if worker_count == 2:
            started.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            # Simulate bounded local writer/process cleanup on cancellation.
            await release.wait()
            raise
        finally:
            finished.append(timestamp)
        return True, timestamp

    monkeypatch.setattr(screenshot_utils, "select_frame", frame)
    task = asyncio.create_task(screenshot_utils.generate_screenshots(
        str(source), count=2, duration=10, work_dir=str(folder), overlay_timestamps=False,
    ))
    try:
        await asyncio.wait_for(started.wait(), 1)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        assert len(list(folder.iterdir())) == 3
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert len(finished) == 2
    assert list(folder.iterdir()) == [prior]
    assert prior.read_bytes() == b"keep"


@pytest.mark.asyncio
async def test_failed_replacement_cleans_only_this_runs_local_gallery(monkeypatch, tmp_path):
    source = tmp_path / "fixture.mkv"
    source.touch()
    folder = tmp_path / "gallery"
    folder.mkdir()
    prior = folder / "prior.jpg"
    prior.write_bytes(b"keep")
    monkeypatch.setattr(_bot, "chapter_skip_frames", False)
    monkeypatch.setattr(screenshot_utils, "_helper_screenshot_threads_and_conc", lambda: (1, 2))

    async def frame(_extract, timestamp, _duration, output):
        if timestamp < 5:
            Path(output).write_bytes(b"primary")
            return True, timestamp
        if abs(timestamp - 6.667) < 0.001:
            return False, timestamp
        Path(output).write_bytes(b"replacement")
        raise OSError("synthetic replacement failure")

    monkeypatch.setattr(screenshot_utils, "select_frame", frame)
    with pytest.raises(OSError, match="synthetic replacement failure"):
        await screenshot_utils.generate_screenshots(
            str(source), count=2, duration=10, work_dir=str(folder), overlay_timestamps=False,
        )
    assert list(folder.iterdir()) == [prior]
    assert prior.read_bytes() == b"keep"


@pytest.mark.asyncio
async def test_gallery_waits_for_badge_writer_before_cancel_cleanup(monkeypatch, tmp_path):
    import threading

    source = tmp_path / "fixture.mkv"
    source.touch()
    folder = tmp_path / "gallery"
    folder.mkdir()
    prior = folder / "prior.jpg"
    prior.write_bytes(b"keep")
    monkeypatch.setattr(_bot, "chapter_skip_frames", False)
    monkeypatch.setattr(screenshot_utils, "_helper_screenshot_threads_and_conc", lambda: (1, 1))
    writing = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    async def frame(_extract, timestamp, _duration, output):
        Path(output).write_bytes(b"frame")
        return True, timestamp

    def badge(path, _timestamp, **_kwargs):
        writing.set()
        try:
            if not release.wait(3):
                raise TimeoutError("synthetic badge writer")
            Path(path).write_bytes(b"last atomic badge output")
            return True
        finally:
            finished.set()

    monkeypatch.setattr(screenshot_utils, "select_frame", frame)
    monkeypatch.setattr(screenshot_utils, "overlay_timestamp_badge", badge)
    task = asyncio.create_task(screenshot_utils.generate_screenshots(
        str(source), count=1, duration=10, work_dir=str(folder),
    ))
    try:
        assert await asyncio.to_thread(writing.wait, 1)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        assert not finished.is_set()
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert await asyncio.to_thread(finished.wait, 1)
    assert list(folder.iterdir()) == [prior]
    assert prior.read_bytes() == b"keep"
