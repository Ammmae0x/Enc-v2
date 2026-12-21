"""Thumbnail timestamps should identify when an explicitly delayed frame exists."""
import shutil
import subprocess

import pytest

from bot.utils import media_profile, os_utils


@pytest.mark.parametrize("smart", [False, True])
async def test_cached_video_timing_keeps_thumbnail_inside_delayed_track(tmp_path, smart):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools not installed")
    source = tmp_path / "delayed-video.mp4"
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:d=60",
            "-itsoffset", "20", "-f", "lavfi", "-i", "testsrc2=s=96x64:r=20:d=1",
            "-map", "1:v", "-map", "0:a", "-c:v", "libx264", "-threads", "1",
            "-c:a", "aac", str(source),
        ], check=True, timeout=30,
    )
    profile = await media_profile.probe_media_profile(str(source))
    assert media_profile.visual_track_start_offset(profile) == pytest.approx(20)
    args = {"output": str(tmp_path / "thumb.jpg"), "duration": 60, "with_dur": True, "with_timestamp": True}
    if smart:
        result = await os_utils.select_best_video_thumbnail(str(source), **args)
    else:
        result = await os_utils.get_video_thumbnail(str(source), force_legacy=True, **args)
    assert result is not None
    path, duration, timestamp = result
    assert path == args["output"] and duration == 60
    assert 20 <= timestamp < 21
