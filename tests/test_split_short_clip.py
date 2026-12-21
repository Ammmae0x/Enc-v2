"""Duration-based splitting keeps valid videos shorter than half a second."""

import shutil
import subprocess

import pytest

from bot.utils import sample_utils


@pytest.mark.asyncio
@pytest.mark.parametrize("frames", [1, 4])
async def test_duration_split_keeps_short_video(tmp_path, frames):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools not installed")
    src = tmp_path / "short.mp4"
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=red:s=64x64:r=25",
            "-frames:v", str(frames), "-c:v", "libx264", "-threads", "1", str(src),
        ],
        check=True,
        timeout=20,
    )
    meta = await sample_utils.probe_media_details(str(src))
    duration = frames / 25
    assert meta["duration"] == pytest.approx(duration)
    ranges = sample_utils.compute_split_ranges(meta["duration"], chunk_seconds=600.0)
    assert ranges == [(0.0, duration, "Part01")]
    start, end, _ = ranges[0]
    part = await sample_utils.run_trim_clip(
        str(src), str(tmp_path / "out"), start, end, out_filename="short_Part01.mp4",
        has_audio=False,
    )
    part_meta = await sample_utils.probe_media_details(part)
    assert part_meta["duration"] == pytest.approx(duration)
    assert part_meta["vcodec"] == "h264"
