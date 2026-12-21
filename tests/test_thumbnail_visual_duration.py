"""A long audio tail must not hide the video's available thumbnail frames."""
import shutil
import subprocess

import pytest
from PIL import Image

from bot.utils import os_utils


@pytest.mark.parametrize("smart", [False, True])
async def test_thumbnail_sampling_ignores_audio_only_tail(tmp_path, smart):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools not installed")
    source = tmp_path / "audio-tail.mp4"
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=96x64:r=20:d=1",
            "-f", "lavfi", "-i", "sine=frequency=440:d=25", "-map", "0:v", "-map", "1:a",
            "-c:v", "libx264", "-threads", "1", "-c:a", "aac", str(source),
        ],
        check=True, timeout=30,
    )
    output = str(tmp_path / "thumbnail.jpg")
    opts = {"output": output, "duration": 25, "with_dur": True, "with_timestamp": True}
    if smart:
        thumbnail = await os_utils.select_best_video_thumbnail(str(source), **opts)
    else:
        thumbnail = await os_utils.get_video_thumbnail(str(source), force_legacy=True, **opts)
    assert thumbnail is not None
    path, duration, timestamp = thumbnail
    assert path == output and duration == 25 and 0 <= timestamp < 1
    with Image.open(path) as image:
        assert image.width == 320
