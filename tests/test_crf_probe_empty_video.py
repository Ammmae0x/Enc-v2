"""Container headers are not valid samples when no video frames were encoded."""
import shutil
import subprocess

import pytest

from bot.utils import target_size


async def test_crf_probe_rejects_an_empty_video_output(tmp_path):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools not installed")
    source = tmp_path / "audio-tail.mp4"
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=64x64:r=12:d=3",
            "-f", "lavfi", "-i", "sine=frequency=440:d=12", "-map", "0:v", "-map", "1:a",
            "-c:v", "libx264", "-threads", "1", "-c:a", "aac", str(source),
        ], check=True, timeout=30,
    )
    with pytest.raises(RuntimeError, match="CRF probe slice 0 failed"):
        await target_size._run_probe_slices(
            str(source), ["-c:v", "libx264", "-threads", "1"], "-crf", [(8.0, 1.0)],
            25, str(tmp_path), "empty",
        )
    assert await target_size._run_probe_slices(
        str(source), ["-c:v", "libx264", "-threads", "1"], "-crf", [(1.0, 1.0)],
        25, str(tmp_path), "valid",
    ) > 0
