"""Stereo normalization measures the stereo mix that will actually be delivered."""

import shutil
import subprocess

import pytest

from bot.utils import audio_utils, media_profile


@pytest.mark.asyncio
async def test_norm_stereo_reaches_target_after_surround_downmix(tmp_path):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools not installed")
    surround = tmp_path / "surround.mkv"
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=blue:s=64x64:d=4",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=4",
            "-af", "pan=5.1|BL=c0|BR=c0", "-c:a", "pcm_s16le",
            "-c:v", "libx264", "-threads", "1", str(surround),
        ],
        timeout=25, check=True,
    )
    output, _ = await audio_utils.normalize_audio_remux(
        str(surround), str(tmp_path / "normalized"), audio_utils.NormOptions(channels=2),
        timeout=30,
    )
    profile = await media_profile.probe_media_profile(output, raise_on_error=True)
    assert profile["audio_tracks"][0]["channels"] == 2
    actual = await audio_utils.analyze_loudness(output, timeout=20)
    assert actual is not None
    assert actual["input_i"] == pytest.approx(-16.0, abs=1.0)
