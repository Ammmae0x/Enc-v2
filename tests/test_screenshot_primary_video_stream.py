"""Screenshot sampling and image extraction should use the same video track."""
import shutil
import subprocess

import pytest
from PIL import Image

from bot.utils.screenshot_utils import generate_screenshots


async def test_screenshots_extract_from_primary_video_track(tmp_path):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools not installed")
    source = tmp_path / "two-video-tracks.mkv"
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=red:s=64x64:d=3",
            "-f", "lavfi", "-i", "color=blue:s=160x96:d=5", "-map", "0:v", "-map", "1:v",
            "-c:v", "libx264", "-threads", "1", "-disposition:v:0", "0",
            "-disposition:v:1", "0", str(source),
        ],
        check=True, timeout=30,
    )
    frames = await generate_screenshots(
        str(source), count=2, work_dir=str(tmp_path / "frames"), overlay_timestamps=False,
    )
    assert len(frames) == 2 and all(0 <= ts < 3 for ts, _ in frames)
    for _, frame_path in frames:
        with Image.open(frame_path) as image:
            assert image.size == (64, 64)
            r, _, b = image.convert("RGB").getpixel((32, 32))
        assert r > 200 and b < 30
