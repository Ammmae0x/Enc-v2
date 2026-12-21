"""Automatic deinterlacing should sample actual video, not a long audio-only tail."""

import shutil
import subprocess

import pytest

from bot.utils import intel_settings, video_intel
from bot.utils.media_profile import probe_media_profile


@pytest.mark.asyncio
@pytest.mark.parametrize("delay", [0, 18])
async def test_interlace_probe_uses_video_duration_not_long_audio_tail(tmp_path, delay):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools not installed")
    source = str(tmp_path / "interlaced.mp4")
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-itsoffset", str(delay),
            "-f", "lavfi", "-i", "testsrc2=s=128x96:r=50:d=6",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=60",
            "-map", "0:v", "-map", "1:a", "-vf", "interlace=scan=tff",
            "-c:v", "libx264", "-flags", "+ilme+ildct", "-x264-params", "tff=1",
            "-threads", "1", "-c:a", "aac", source,
        ],
        check=True, timeout=25,
    )
    profile = await probe_media_profile(source)
    assert profile["duration"] == pytest.approx(60, abs=0.1)
    assert float(profile["video_streams"][0]["duration"]) == pytest.approx(6, abs=0.1)
    out = str(tmp_path / "out.mp4")
    cmd = ["ffmpeg", "-i", source, "-c:v", "libx264", out]
    settings = dict(intel_settings.DEFAULTS, auto_deinterlace=True)
    info = {}

    updated = await video_intel.prepare(cmd, source, out, "clip", settings, info)

    assert info.get("interlaced") is True
    assert any("bwdif" in token for token in updated)
