"""Short re-encoded clips should keep the requested cut duration."""

import shutil
import subprocess

import pytest

from bot.utils import sample_utils


@pytest.mark.asyncio
async def test_reencoded_trim_keeps_two_frame_range(tmp_path):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools not installed")
    src = tmp_path / "source.mp4"
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=64x64:r=25:d=0.4",
            "-c:v", "libx264", "-threads", "1", str(src),
        ],
        check=True,
        timeout=20,
    )
    clip = await sample_utils.run_trim_clip(
        str(src), str(tmp_path / "out"), 0.04, 0.12,
        out_filename="cut.mp4", reencode=True, has_audio=False,
    )
    details = await sample_utils.run_ffprobe_json(clip)
    video = next(s for s in details["streams"] if s["codec_type"] == "video")
    assert int(video["nb_frames"]) == 2
    assert float(video["duration"]) == pytest.approx(0.08)
