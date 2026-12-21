"""Normalize the signal as it will sound after an explicit layout conversion."""

import asyncio
import shutil
import subprocess

import pytest

from bot.utils import audio_utils, sample_utils


@pytest.mark.parametrize("channels", [1, 6, 8])
async def test_norm_uses_output_channel_layout_for_both_passes(tmp_path, channels):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools not installed")
    source = str(tmp_path / "stereo.mkv")
    await asyncio.to_thread(
        subprocess.run,
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=440:duration=4",
         "-af", "pan=stereo|c0=c0|c1=c0", "-c:a", "pcm_s16le", source],
        check=True, timeout=20,
    )
    opts, _ = audio_utils.parse_norm_args(f"-ac {channels} -c flac -i -16")
    out, _ = await audio_utils.normalize_audio_remux(
        source, str(tmp_path / "normalized"), opts, timeout=25,
    )
    meta = await sample_utils.probe_media_details(out)
    assert meta["audio_streams"][0]["channels"] == channels
    measured = await audio_utils.analyze_loudness(out, timeout=20)
    assert measured is not None
    assert measured["input_i"] == pytest.approx(-16.0, abs=0.8)


@pytest.mark.parametrize("flag", ["-i", "-tp", "-lra"])
def test_norm_rejects_nan_before_running_ffmpeg(flag):
    with pytest.raises(ValueError, match="must be between"):
        audio_utils.parse_norm_args(f"{flag} nan")
