"""MJPEG requires full-range pixels even for limited-range video sources."""

import json
import shutil
import subprocess

import pytest
from PIL import Image

from bot.utils import sample_utils, screenshot_utils


@pytest.mark.parametrize("color_range,levels", [("tv", (16, 235)), ("pc", (0, 255))])
@pytest.mark.parametrize("pix_fmt", ["yuv420p", "yuv444p"])
async def test_screenshot_explicitly_converts_jpeg_range(tmp_path, monkeypatch, color_range, levels, pix_fmt):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg and ffprobe required")
    source = tmp_path / "neutral.mkv"
    output = tmp_path / "neutral.jpg"
    low, high = levels
    graph = (
        f"nullsrc=s=96x64:r=4:d=2,format={pix_fmt},"
        f"geq=lum='if(lt(X,W/2),{low},{high})':cb=128:cr=128"
    )
    subprocess.run([
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", graph,
        "-c:v", "libx264", "-preset", "ultrafast", "-qp", "0",
        "-pix_fmt", pix_fmt, "-color_range", color_range, "-threads", "1", str(source),
    ], check=True, timeout=30)
    original = source.read_bytes()
    real_run = sample_utils.run_subprocess_exec
    calls = []

    async def record(args, **kw):
        calls.append(list(args))
        return await real_run(args, **kw)

    monkeypatch.setattr(sample_utils, "run_subprocess_exec", record)
    assert await screenshot_utils._extract_frame(str(source), 0.5, str(output), low_memory=True)
    argv, = calls
    assert "out_range=pc" in argv[argv.index("-vf") + 1]
    assert argv[argv.index("-color_range") + 1] == "pc"
    with Image.open(output) as image:
        assert image.size == (96, 64)
        rgb = image.convert("RGB")
        try:
            assert max(rgb.getpixel((12, 32))) <= 5
            assert min(rgb.getpixel((84, 32))) >= 250
        finally:
            rgb.close()
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=color_range", "-of", "json", str(output)],
        check=True, capture_output=True, text=True, timeout=10,
    )
    assert json.loads(probe.stdout)["streams"][0]["color_range"] == "pc"
    assert source.read_bytes() == original
