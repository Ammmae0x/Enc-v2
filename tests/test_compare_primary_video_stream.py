"""Compare output frames must represent the same stream as the quality metrics."""
import shutil
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from bot.utils import compare_utils


async def test_compare_png_and_metrics_use_same_video_stream(tmp_path, monkeypatch):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools not installed")
    source = tmp_path / "two-video-tracks.mkv"
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=red:s=64x64:d=3",
            "-f", "lavfi", "-i", "color=blue:s=160x96:d=5", "-map", "0:v", "-map", "1:v",
            "-c:v", "libx264", "-threads", "1", "-disposition:v:0", "0",
            "-disposition:v:1", "0", str(source),
        ],
        check=True, timeout=30,
    )
    encoded = tmp_path / "primary-only.mkv"
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-i", str(source), "-map", "0:V:0",
            "-c", "copy", str(encoded),
        ],
        check=True, timeout=30,
    )

    images = []
    render = compare_utils.render_compare_png

    def inspect_and_render(pairs, *args, **kwargs):
        for _, _, src_frame, encoded_frame in pairs:
            for file in (src_frame, encoded_frame):
                with Image.open(file) as image:
                    images.append((image.size, image.convert("RGB").getpixel((32, 32))))
        return render(pairs, *args, **kwargs)

    monkeypatch.setattr(compare_utils, "check_libvmaf_available", AsyncMock(return_value=False))
    monkeypatch.setattr(compare_utils, "render_compare_png", inspect_and_render)
    report = await compare_utils.run_quality_comparison(
        str(source), str(encoded), str(tmp_path / "report"), timeout_per_clip=25,
    )
    assert report["metrics"]["ssim"] == pytest.approx(1.0)
    assert report["png_path"] and Path(report["png_path"]).is_file()
    assert images and all(size == (64, 64) and r > 200 and b < 30 for size, (r, _, b) in images)
