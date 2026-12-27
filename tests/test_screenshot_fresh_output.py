"""Screenshot extraction must not adopt or destroy an existing image."""

import shutil
import subprocess
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from bot.utils.screenshot_utils import _extract_frame, cleanup_screenshots, generate_screenshots


async def test_failed_frame_extraction_preserves_existing_jpeg(tmp_path):
    if not shutil.which("ffmpeg"):
        pytest.skip("FFmpeg required")
    invalid = tmp_path / "invalid.mkv"
    invalid.write_bytes(b"not video")
    output = tmp_path / "screenshot.jpg"
    Image.new("RGB", (320, 180), "red").save(output, "JPEG")
    original = output.read_bytes()
    assert not await _extract_frame(str(invalid), 0.5, str(output))
    assert output.read_bytes() == original


async def test_nonempty_screenshot_folder_keeps_existing_images(tmp_path):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools required")
    source = tmp_path / "clip.mkv"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi",
         "-i", "testsrc2=s=320x180:r=12:d=2", "-c:v", "libx264",
         "-threads", "1", str(source)],
        check=True, timeout=20,
    )
    folder = tmp_path / "shared"
    folder.mkdir()
    old = folder / "screenshot_001.jpg"
    Image.new("RGB", (32, 32), "red").save(old, "JPEG")
    original = old.read_bytes()
    frames = await generate_screenshots(
        str(source), count=1, work_dir=str(folder), overlay_timestamps=False
    )
    assert len(frames) == 1
    assert frames[0][1] != str(old)
    assert old.read_bytes() == original
    cleanup_screenshots(frames, folder=str(folder))
    assert old.read_bytes() == original


async def test_empty_successful_ffmpeg_seek_does_not_return_old_image(tmp_path, monkeypatch):
    from bot.utils import screenshot_utils

    output = tmp_path / "old.jpg"
    Image.new("RGB", (64, 64), "red").save(output, "JPEG")
    original = output.read_bytes()

    class EmptyProcess:
        returncode = 0

        def __init__(self):
            self.stdout = AsyncMock()
            self.stdout.read.return_value = b""
            self.stderr = AsyncMock()
            self.stderr.read.return_value = b""

        async def wait(self):
            return self.returncode

    async def fake_process(*args, **kwargs):
        return EmptyProcess()

    monkeypatch.setattr(screenshot_utils.asyncio, "create_subprocess_exec", fake_process)
    assert not await _extract_frame("fixture.mkv", 3, str(output))
    assert output.read_bytes() == original
    assert list(tmp_path.iterdir()) == [output]


async def test_cancelled_frame_extraction_keeps_old_image(tmp_path, monkeypatch):
    import asyncio

    from bot.utils import screenshot_utils

    output = tmp_path / "old.jpg"
    Image.new("RGB", (64, 64), "red").save(output, "JPEG")
    original = output.read_bytes()
    started = asyncio.Event()

    class PartialProcess:
        returncode = None
        pid = None

        def __init__(self, candidate):
            self.candidate = candidate
            self.stopped = asyncio.Event()
            self.stdout = AsyncMock()
            self.stdout.read.return_value = b""
            self.stderr = AsyncMock()
            self.stderr.read.side_effect = self.read_stderr

        async def read_stderr(self, size):
            with open(self.candidate, "wb") as fh:
                fh.write(b"partial")
            started.set()
            await self.stopped.wait()
            return b""

        def kill(self):
            self.returncode = -9
            self.stopped.set()

        async def wait(self):
            await self.stopped.wait()
            return self.returncode

    async def fake_process(*args, **kwargs):
        return PartialProcess(args[-2])

    monkeypatch.setattr(screenshot_utils.asyncio, "create_subprocess_exec", fake_process)
    task = asyncio.create_task(_extract_frame("fixture.mkv", 3, str(output)))
    await asyncio.wait_for(started.wait(), timeout=2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert output.read_bytes() == original
    assert list(tmp_path.iterdir()) == [output]
