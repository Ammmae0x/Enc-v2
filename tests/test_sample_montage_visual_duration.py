"""Sample montages must not seek past the end of the video track."""
import shutil
import subprocess

import pytest

from bot.utils import sample_utils


async def test_sample_montage_skips_audio_only_tail(tmp_path):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools not installed")
    source = tmp_path / "audio-tail.mp4"
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=96x64:r=20:d=4",
            "-f", "lavfi", "-i", "sine=frequency=440:d=25", "-map", "0:v", "-map", "1:a",
            "-c:v", "libx264", "-threads", "1", "-c:a", "aac", str(source),
        ], check=True, timeout=30,
    )
    opts, _ = sample_utils.parse_sample_args("-t 60 -n 2 -trim 0 -nostamp -nofade")
    result, segments, _ = await sample_utils.generate_sample_montage(
        str(source), str(tmp_path / "montage"), opts,
    )
    assert segments == [(0.0, 2.0), (2.0, 2.0)]
    rendered = await sample_utils.probe_media_details(result)
    assert rendered["duration"] == pytest.approx(4.0, abs=0.12)
    assert rendered["video_streams"]
