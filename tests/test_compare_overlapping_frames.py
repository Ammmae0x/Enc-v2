"""Quality metrics must not compare a real frame to a manufactured frozen tail."""

import asyncio
import math
import shutil
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from bot.utils import compare_utils


async def test_quality_comparison_only_scores_overlapping_decoded_frames(tmp_path, monkeypatch):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools are unavailable")

    async def ffmpeg(*args):
        await asyncio.to_thread(
            subprocess.run, ["ffmpeg", "-v", "error", *args],
            check=True, timeout=20,
        )

    reference = str(tmp_path / "ref.mkv")
    encoded = str(tmp_path / "encoded.mkv")
    # The audio tail and a stale Matroska duration tag say two seconds,
    # but only the first second contains reference video frames.
    await ffmpeg(
        "-f", "lavfi", "-i", "color=red:s=64x64:r=10:d=1",
        "-f", "lavfi", "-i", "sine=duration=2",
        "-c:v", "ffv1", "-c:a", "pcm_s16le",
        "-metadata:s:v:0", "DURATION-eng=00:00:02.000000000", reference,
    )
    await ffmpeg(
        "-f", "lavfi", "-i", "color=red:s=64x64:r=10:d=1",
        "-f", "lavfi", "-i", "color=blue:s=64x64:r=10:d=1",
        "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0",
        "-c:v", "ffv1", encoded,
    )
    monkeypatch.setattr(compare_utils, "check_libvmaf_available", AsyncMock(return_value=False))
    result = await compare_utils.run_quality_comparison(reference, encoded, str(tmp_path))
    assert result["metrics"]["ssim"] == pytest.approx(1.0)
    assert math.isinf(result["metrics"]["psnr"])
    assert result["png_path"] and Path(result["png_path"]).is_file()
