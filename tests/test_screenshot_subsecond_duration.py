import shutil
import subprocess
from pathlib import Path

import pytest

from bot.utils.os_utils import get_video_metadata
from bot.utils.screenshot_utils import generate_screenshots


@pytest.mark.asyncio
async def test_screenshot_generator_probes_fractional_duration_of_microclip(tmp_path):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools not installed")
    source = tmp_path / "microclip.mp4"
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=red:s=64x64:r=25:d=0.4",
            "-c:v", "libx264", "-threads", "1", str(source),
        ],
        check=True, timeout=30,
    )
    assert (await get_video_metadata(source))[0] == 0  # legacy caller contract
    frames = await generate_screenshots(
        str(source), count=6, work_dir=str(tmp_path / "screens"),
        overlay_timestamps=False,
    )
    assert len(frames) == 1
    timestamp, path = frames[0]
    assert 0 < timestamp < 0.4
    assert Path(path).stat().st_size > 0
