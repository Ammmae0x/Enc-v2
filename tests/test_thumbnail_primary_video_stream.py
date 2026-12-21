"""Telegram thumbnails should depict the same primary track as the video profile."""
import shutil
import subprocess

import pytest
from PIL import Image

from bot.utils import os_utils


@pytest.mark.parametrize("smart", [False, True])
async def test_thumbnail_uses_primary_video_track(tmp_path, smart):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools not installed")
    source = tmp_path / "two-video-tracks.mkv"
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=red:s=64x64:d=4",
            "-f", "lavfi", "-i", "color=blue:s=160x96:d=5", "-map", "0:v", "-map", "1:v",
            "-c:v", "libx264", "-threads", "1", "-disposition:v:0", "0",
            "-disposition:v:1", "0", str(source),
        ],
        check=True, timeout=30,
    )
    output = str(tmp_path / "thumbnail.jpg")
    if smart:
        path = await os_utils.select_best_video_thumbnail(str(source), output=output, duration=4)
    else:
        path = await os_utils.get_video_thumbnail(str(source), output=output, duration=4, force_legacy=True)
    assert path == output
    with Image.open(path) as image:
        assert image.size == (320, 320)
        r, _, b = image.convert("RGB").getpixel((160, 160))
    assert r > 200 and b < 30
