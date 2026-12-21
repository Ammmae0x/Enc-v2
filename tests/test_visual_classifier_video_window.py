"""Content classification should sample the picture rather than the audio tail."""

import shutil
import subprocess

import pytest

from bot.utils import content_classifier
from bot.utils.media_profile import probe_media_profile


@pytest.mark.asyncio
async def test_static_delayed_picture_is_still_classified_with_a_longer_audio_track(tmp_path):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools not installed")
    src = tmp_path / "clip.mp4"
    subprocess.run(
        [
            "ffmpeg", "-v", "error",
            "-itsoffset", "2", "-f", "lavfi", "-i", "color=blue:s=128x72:r=10:d=4",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=12",
            "-c:v", "libx264", "-threads", "1", "-c:a", "aac", str(src),
        ],
        check=True,
        timeout=20,
    )
    profile = await probe_media_profile(str(src))
    assert profile["duration"] == pytest.approx(12.0, abs=0.1)
    assert float(profile["video_streams"][0]["start_time"]) == pytest.approx(2.0)
    assert float(profile["video_streams"][0]["duration"]) == pytest.approx(4.0)

    assert await content_classifier.detect(str(src), src.name, profile) == ("screencast", 0.76)
