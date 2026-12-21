"""Comparison aligns the same video content even when container start offsets differ."""
import shutil
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from PIL import Image, ImageChops

from bot.utils import compare_utils


async def test_compare_aligns_identical_video_tracks_with_different_offsets(tmp_path, monkeypatch):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools not installed")
    base = tmp_path / "picture.mp4"
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=96x64:r=20:d=4",
            "-c:v", "libx264", "-threads", "1", str(base),
        ], check=True, timeout=30,
    )
    for label, offset in (("source", 5), ("processed", 1)):
        subprocess.run(
            [
                "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:d=12",
                "-itsoffset", str(offset), "-i", str(base), "-map", "1:v", "-map", "0:a",
                "-c:v", "copy", "-c:a", "aac", str(tmp_path / f"{label}.mp4"),
            ], check=True, timeout=30,
        )
    monkeypatch.setattr(compare_utils, "check_libvmaf_available", AsyncMock(return_value=False))
    render = compare_utils.render_compare_png
    compared = []

    def check_frames(pairs, *args, **kwargs):
        for timestamp, _, src, encoded in pairs:
            with Image.open(src) as a, Image.open(encoded) as b:
                assert ImageChops.difference(a.convert("RGB"), b.convert("RGB")).getbbox() is None
            compared.append(timestamp)
        return render(pairs, *args, **kwargs)

    monkeypatch.setattr(compare_utils, "render_compare_png", check_frames)
    result = await compare_utils.run_quality_comparison(
        str(tmp_path / "source.mp4"), str(tmp_path / "processed.mp4"),
        str(tmp_path / "compare"), timeout_per_clip=25,
    )
    assert result["metrics"]["ssim"] == pytest.approx(1.0)
    assert result["metrics"]["clips"][0]["start_s"] == pytest.approx(5.0)
    assert compared == [pytest.approx(7.0)]
    assert result["png_path"] and Path(result["png_path"]).is_file()
