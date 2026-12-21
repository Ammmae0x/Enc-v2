"""Visual comparisons must sample the video track, not an audio-only tail."""

import shutil
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from bot.utils import compare_utils


@pytest.mark.asyncio
async def test_compare_uses_video_duration_when_audio_runs_longer(tmp_path, monkeypatch):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools not installed")
    source = tmp_path / "source.mp4"
    copy = tmp_path / "encoded.mp4"
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=blue:s=64x64:r=12:d=1",
            "-f", "lavfi", "-i", "sine=frequency=440:d=10",
            "-map", "0:v", "-map", "1:a", "-c:v", "libx264", "-c:a", "aac",
            "-threads", "1", str(source),
        ],
        check=True,
        timeout=30,
    )
    shutil.copyfile(source, copy)
    monkeypatch.setattr(compare_utils, "check_libvmaf_available", AsyncMock(return_value=False))
    result = await compare_utils.run_quality_comparison(
        str(source), str(copy), str(tmp_path / "compare"), timeout_per_clip=25,
    )
    assert result["src_meta"]["duration"] == pytest.approx(10.0)
    assert len(result["metrics"]["clips"]) == 1
    assert result["metrics"]["clips"][0]["duration_s"] == pytest.approx(1.0)
    assert result["metrics"]["ssim"] == pytest.approx(1.0)
    assert result["png_path"] and Path(result["png_path"]).is_file()
