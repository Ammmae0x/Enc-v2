"""Auto-crop samples must be taken from the video frames, not an audio-only region."""
import shutil
import subprocess

import pytest

from bot.utils import media_profile, video_filters


async def test_autocrop_detects_letterbox_on_delayed_video_with_long_audio(tmp_path):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools not installed")
    source = tmp_path / "delayed-letterbox.mp4"
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:d=40",
            "-itsoffset", "5", "-f", "lavfi", "-i", "testsrc2=s=160x96:r=12:d=12",
            "-map", "1:v", "-map", "0:a", "-vf", "pad=160:160:0:32:black",
            "-c:v", "libx264", "-threads", "1", "-c:a", "aac", str(source),
        ], check=True, timeout=30,
    )
    profile = await media_profile.probe_media_profile(str(source))
    assert media_profile.visual_track_start_offset(profile) == pytest.approx(5.0)
    crop = await video_filters.detect_consensus_crop(
        str(source), profile["duration"], width=profile["width"], height=profile["height"],
    )
    assert crop == "crop=160:96:0:32"
