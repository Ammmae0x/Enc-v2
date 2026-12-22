"""Dense portrait frames should still produce a bounded dashboard preview."""

import shutil
import subprocess
from io import BytesIO

import pytest
from PIL import Image

from bot.web import media


async def test_dense_portrait_preview_falls_back_within_image_budget(tmp_path):
    if not shutil.which("ffmpeg"):
        pytest.skip("FFmpeg required")
    video = tmp_path / "dense-portrait.mkv"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
         "nullsrc=s=720x1280:r=2:d=1,noise=alls=100:allf=t+u",
         "-c:v", "ffv1", "-threads", "1", str(video)],
        check=True, timeout=20,
    )
    original = video.read_bytes()
    data = await media.frame(str(video), 0)
    assert 0 < len(data) <= 262144
    with Image.open(BytesIO(data)) as image:
        assert image.width <= 720 and image.height <= 1280
        assert abs(image.width / image.height - 720 / 1280) < 0.01
    assert video.read_bytes() == original


async def test_oversized_jpeg_retries_once_and_releases_both_processes(monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock

    from aiohttp import web

    processes = []
    for _ in range(2):
        stream = asyncio.StreamReader()
        stream.feed_data(b"\xff\xd8" + b"x" * 262143)
        proc = SimpleNamespace(stdout=stream, kill=Mock(side_effect=stream.feed_eof),
                               wait=AsyncMock(), returncode=None)
        processes.append(proc)
    spawn = AsyncMock(side_effect=processes)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)

    with pytest.raises(web.HTTPNotFound):
        await asyncio.wait_for(media.frame(__file__, 0), timeout=1)

    assert spawn.await_count == 2
    for proc in processes:
        proc.kill.assert_called_once()
        proc.wait.assert_awaited_once()
