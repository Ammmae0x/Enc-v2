"""Oversize thumbnail recovery must publish to the job's own destination."""
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from bot.utils import os_utils


@pytest.mark.asyncio
@pytest.mark.parametrize("oversize", [False, True])
async def test_smart_thumbnail_publishes_right_sized_winner(tmp_path, monkeypatch, oversize):
    monkeypatch.chdir(tmp_path)
    source = tmp_path / "source.mp4"
    source.touch()
    output = tmp_path / "own-job.jpg"
    sibling = tmp_path / "thumb2.jpg"
    sibling.write_bytes(b"another job's thumbnail")
    monkeypatch.setattr(os_utils, "_cached_thumbnail_window", AsyncMock(return_value=(0, 1)))
    monkeypatch.setattr(os_utils, "get_smart_thumbnail_timestamps", lambda _duration: [0.5])
    monkeypatch.setattr(os_utils, "_score_thumbnail_frame", lambda _path: 10.0)

    async def extract(argv):
        candidate = Path(argv[-2])
        with Image.new("RGB", (320, 180), "green") as im:
            im.save(candidate, "JPEG")
        if oversize:
            # Neutral padded JPEG: decoded pixels remain identical.
            with candidate.open("ab") as stream:
                stream.write(b" " * (210 * 1024))
        return None, "", ""

    monkeypatch.setattr(os_utils, "enshell", extract)
    result = await os_utils.select_best_video_thumbnail(
        str(source), output=str(output), duration=1, with_timestamp=True
    )
    assert result == (str(output), 0.5)
    assert sibling.read_bytes() == b"another job's thumbnail"
    assert 0 < output.stat().st_size <= 200 * 1024
    with Image.open(output) as image:
        assert image.size == (320, 180)
    assert not list(tmp_path.glob("sthumb_*"))


@pytest.mark.asyncio
async def test_cancelled_thumbnail_resize_finishes_before_workspace_cleanup(tmp_path, monkeypatch):
    import asyncio
    import threading

    source = tmp_path / "source.mp4"
    source.touch()
    output = tmp_path / "own-job.jpg"
    monkeypatch.setattr(os_utils, "_cached_thumbnail_window", AsyncMock(return_value=(0, 1)))
    monkeypatch.setattr(os_utils, "get_smart_thumbnail_timestamps", lambda _duration: [0.5])
    monkeypatch.setattr(os_utils, "_score_thumbnail_frame", lambda _path: 10.0)
    original_save = Image.Image.save
    started, release = threading.Event(), threading.Event()
    observed = []

    def save(img, target, *args, **kwargs):
        path = Path(target)
        if path.name == "resized_winner.jpg":
            started.set()
            assert release.wait(5)
            observed.append(path.parent.is_dir())
        return original_save(img, target, *args, **kwargs)

    monkeypatch.setattr(Image.Image, "save", save)

    async def extract(argv):
        candidate = Path(argv[-2])
        with Image.new("RGB", (320, 180), "green") as im:
            im.save(candidate, "JPEG")
        with candidate.open("ab") as stream:
            stream.write(b" " * (210 * 1024))
        return None, "", ""

    monkeypatch.setattr(os_utils, "enshell", extract)
    task = asyncio.create_task(os_utils.select_best_video_thumbnail(
        str(source), output=str(output), duration=1
    ))
    try:
        assert await asyncio.to_thread(started.wait, 3)
        task.cancel()
        await asyncio.sleep(0.05)
        assert not task.done()
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert observed == [True]
    assert not output.exists()
    assert not list(tmp_path.glob("sthumb_*"))
