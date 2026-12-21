import shutil
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from bot.utils import compare_utils


@pytest.mark.asyncio
@pytest.mark.parametrize("frames", [1, 4])
async def test_compare_keeps_a_frame_pair_for_real_subsecond_video(tmp_path, monkeypatch, frames):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools not installed")
    source = tmp_path / "source.mp4"
    encoded = tmp_path / "encoded.mp4"
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=blue:s=64x64:r=25",
            "-frames:v", str(frames), "-c:v", "libx264", "-threads", "1", str(source),
        ],
        check=True, timeout=30,
    )
    shutil.copyfile(source, encoded)
    monkeypatch.setattr(compare_utils, "check_libvmaf_available", AsyncMock(return_value=False))
    result = await compare_utils.run_quality_comparison(
        str(source), str(encoded), str(tmp_path / "compare"), timeout_per_clip=30,
    )
    assert result["metrics"]["ssim"] == pytest.approx(1.0)
    assert result["metrics"]["clips"][0]["duration_s"] == pytest.approx(frames / 25)
    assert result["png_path"] is not None
    assert Path(result["png_path"]).stat().st_size > 0
