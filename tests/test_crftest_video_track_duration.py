"""CRF test samples and video estimates must not extend into an audio-only tail."""
import shutil
import subprocess

import pytest

from bot.utils import sample_utils


async def test_crftest_skips_audio_only_tail_and_preserves_full_file_duration(tmp_path):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools not installed")
    source = tmp_path / "audio-tail.mp4"
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=96x64:r=20:d=4",
            "-f", "lavfi", "-i", "sine=frequency=440:d=25", "-map", "0:v", "-map", "1:a",
            "-c:v", "libx264", "-threads", "1", "-c:a", "aac", str(source),
        ],
        check=True, timeout=30,
    )
    opts = 'ffmpeg -i "{}" -c:v libx264 -preset ultrafast -threads 1 -crf 23 "{}"'
    report = await sample_utils.run_crftest(str(source), str(tmp_path / "slices"), [20], opts)
    assert report["source_duration"] == pytest.approx(25.0)
    assert report["segments"] and all(0 <= start < start + duration <= 4 for start, duration in report["segments"])
    assert report["sample_duration"] > 0
    item = report["results"][0]
    metadata = await sample_utils.probe_media_details(str(source))
    audio_bytes = int(sample_utils._strip_audio_for_estimate(metadata["audio_streams"]) / 8 * 25)
    expected_video = int(item["sample_bytes"] / report["sample_duration"] * 4)
    assert item["projected_bytes"] == expected_video + audio_bytes
