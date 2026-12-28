"""A serial frame budget includes badge work, not just FFmpeg extraction."""
import asyncio
from pathlib import Path

import pytest

from bot.config import _bot
from bot.utils import screenshot_utils as ss


@pytest.mark.parametrize("low_memory,budget", [(True, 4), (False, 1), (False, 2)])
async def test_serial_budget_includes_badging_and_parallel_mode_keeps_overlap(monkeypatch, tmp_path, low_memory, budget):
    source = tmp_path / "fixture.mkv"
    source.touch()
    monkeypatch.setattr(_bot, "chapter_skip_frames", False)
    monkeypatch.setattr(ss, "_helper_screenshot_threads_and_conc", lambda: (1, budget))
    serial = low_memory or budget == 1
    effective_budget = 1 if serial else 5
    entered_badges = asyncio.Event()
    release = asyncio.Event()
    extracted = []
    badged = []
    in_badge = 0
    peak_badges = 0
    real_io = ss.file_io

    async def frame(_extract, ts, _duration, output):
        extracted.append(ts)
        Path(output).write_bytes(b"neutral frame")
        return True, ts

    async def checked_io(fn, *args, **kwargs):
        nonlocal in_badge, peak_badges
        if fn is not ss.overlay_timestamp_badge:
            return await real_io(fn, *args, **kwargs)
        in_badge += 1
        peak_badges = max(peak_badges, in_badge)
        if in_badge >= effective_budget:
            entered_badges.set()
        try:
            await release.wait()
            Path(args[0]).write_bytes(b"neutral badged frame")
            badged.append(args[0])
            return True
        finally:
            in_badge -= 1

    monkeypatch.setattr(ss, "select_frame", frame)
    monkeypatch.setattr(ss, "file_io", checked_io)
    task = asyncio.create_task(ss.generate_screenshots(
        str(source), count=5, duration=30, work_dir=str(tmp_path / "gallery"),
        low_memory=low_memory,
    ))
    try:
        await asyncio.wait_for(entered_badges.wait(), 2)
        await asyncio.sleep(0)
        assert len(extracted) == effective_budget
        assert peak_badges == effective_budget
    finally:
        release.set()
        result = await task
    assert len(result) == len(extracted) == len(badged) == 5
    assert [ts for ts, _ in result] == sorted(extracted)
    assert all(Path(path).read_bytes() == b"neutral badged frame" for _, path in result)


async def test_serial_gallery_cancel_joins_badge_before_cleanup(monkeypatch, tmp_path):
    import threading

    source = tmp_path / "fixture.mkv"
    source.touch()
    folder = tmp_path / "gallery"
    folder.mkdir()
    prior = folder / "prior.jpg"
    prior.write_bytes(b"keep")
    monkeypatch.setattr(_bot, "chapter_skip_frames", False)
    writing = threading.Event()
    release = threading.Event()
    extracted = []

    async def frame(_extract, ts, _duration, output):
        extracted.append(ts)
        Path(output).write_bytes(b"neutral frame")
        return True, ts

    def badge(path, _timestamp, **_kwargs):
        writing.set()
        if not release.wait(5):
            raise TimeoutError("fixture badge")
        Path(path).write_bytes(b"completed badge")
        return True

    monkeypatch.setattr(ss, "select_frame", frame)
    monkeypatch.setattr(ss, "overlay_timestamp_badge", badge)
    task = asyncio.create_task(ss.generate_screenshots(
        str(source), count=5, duration=30, work_dir=str(folder),
        low_memory=True,
    ))
    try:
        assert await asyncio.to_thread(writing.wait, 2)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        assert len(extracted) == 1
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert len(extracted) == 1
    assert list(folder.iterdir()) == [prior]
    assert prior.read_bytes() == b"keep"
