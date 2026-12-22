"""Thumbnail extraction should never return an earlier file as a fresh frame."""

import shutil

import pytest
from PIL import Image

from bot.utils import os_utils


async def test_legacy_thumbnail_failure_does_not_return_stale_destination(tmp_path):
    if not shutil.which("ffmpeg"):
        pytest.skip("FFmpeg required")
    missing = tmp_path / "invalid.mkv"
    missing.write_bytes(b"not video")
    existing = tmp_path / "thumb.jpg"
    Image.new("RGB", (320, 240), (250, 40, 50)).save(existing, format="JPEG")
    stale = existing.read_bytes()
    result = await os_utils.get_video_thumbnail(
        str(missing), output=str(existing), duration=1,
        force_legacy=True, with_timestamp=True,
    )
    assert result is None
    assert existing.read_bytes() == stale


async def test_legacy_thumbnail_last_dark_frame_keeps_successful_timestamp(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    output = tmp_path / "thumb.jpg"
    monkeypatch.setattr(os_utils, "_cached_thumbnail_window", AsyncMock(return_value=(0, 10)))
    monkeypatch.setattr(os_utils._bot, "chapter_skip_frames", False)
    attempts = []

    async def fake_extract(argv):
        attempts.append(float(argv[argv.index("-ss") + 1]))
        if len(attempts) == 1:
            Image.new("RGB", (320, 180), "black").save(argv[-2], "JPEG")
            return SimpleNamespace(returncode=0), "", ""
        # FFmpeg can fail after creating a partial candidate, too.
        with open(argv[-2], "wb") as f:
            f.write(b"partial")
        return SimpleNamespace(returncode=1), "", ""

    monkeypatch.setattr(os_utils, "enshell", fake_extract)
    result = await os_utils.get_video_thumbnail(
        "fixture.mkv", output=str(output), duration=10,
        force_legacy=True, with_timestamp=True,
    )
    assert len(attempts) > 1
    assert result == (str(output), attempts[0])
    with Image.open(output) as image:
        assert image.getpixel((0, 0)) == (0, 0, 0)
    assert list(tmp_path.iterdir()) == [output]


async def test_legacy_thumbnail_cancel_preserves_old_destination(tmp_path, monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock

    output = tmp_path / "thumb.jpg"
    Image.new("RGB", (64, 64), "red").save(output, "JPEG")
    old = output.read_bytes()
    started = asyncio.Event()
    monkeypatch.setattr(os_utils, "_cached_thumbnail_window", AsyncMock(return_value=(0, 10)))
    monkeypatch.setattr(os_utils._bot, "chapter_skip_frames", False)

    async def slow_extract(argv):
        with open(argv[-2], "wb") as f:
            f.write(b"partial candidate")
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(os_utils, "enshell", slow_extract)
    task = asyncio.create_task(os_utils.get_video_thumbnail(
        "fixture.mkv", output=str(output), duration=10, force_legacy=True,
    ))
    await asyncio.wait_for(started.wait(), timeout=2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert output.read_bytes() == old
    assert list(tmp_path.iterdir()) == [output]
