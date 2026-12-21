"""Automatic post-encode comparisons must use matching pictures."""

import shutil
import subprocess

import pytest

from bot.utils import quality_utils
from bot.utils.media_profile import probe_media_profile


@pytest.fixture
def differently_delayed_clips(tmp_path):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools not installed")

    paths = []
    for delay in (2, 5):
        path = tmp_path / f"clip_{delay}.mp4"
        subprocess.run(
            [
                "ffmpeg", "-v", "error",
                "-itsoffset", str(delay), "-f", "lavfi",
                "-i", "testsrc2=s=128x72:r=12:d=4",
                "-f", "lavfi", "-i", "sine=frequency=440:duration=12",
                "-c:v", "libx264", "-threads", "1", "-c:a", "aac", str(path),
            ],
            check=True,
            timeout=20,
        )
        paths.append(path)
    return paths


@pytest.mark.asyncio
async def test_automatic_quality_score_aligns_identical_picture_with_different_start_times(
    differently_delayed_clips,
):
    src, out = differently_delayed_clips
    profile = await probe_media_profile(src)
    result = await quality_utils.metrics(src, out, profile["duration"])
    assert result == {"ssim": 1.0, "psnr": "inf"}
