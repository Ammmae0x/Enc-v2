"""Adding an image watermark must preserve existing input numbering."""

import shutil
import subprocess
from io import BytesIO

import pytest
from PIL import Image

from bot.utils.watermark_utils import apply_watermark_to_ffmpeg_cmd


def test_image_watermark_keeps_external_audio_mapped(tmp_path, monkeypatch):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools not installed")
    monkeypatch.chdir(tmp_path)
    watermark = tmp_path / "fonts" / "image.png"
    watermark.parent.mkdir(exist_ok=True)
    with Image.new("RGBA", (32, 32), (255, 0, 0, 255)) as im:
        im.save(watermark)
    output = tmp_path / "watermarked.mp4"
    command = [
        "ffmpeg", "-v", "error",
        "-f", "lavfi", "-i", "color=blue:s=128x96:r=12:d=1",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
        "-map", "0:v", "-map", "1:a", "-c:v", "libx264", "-c:a", "aac",
        "-filter_complex_threads", "1", "-threads", "1", str(output),
    ]
    argv, note = apply_watermark_to_ffmpeg_cmd(command, {
        "mode": "image", "image_path": str(watermark), "position": "top-left", "opacity": 1,
    })
    assert note and "Image" in note
    subprocess.run(argv, check=True, timeout=25)
    tracks = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "stream=codec_type", "-of", "csv=p=0", str(output)],
        check=True, capture_output=True, text=True, timeout=10,
    )
    assert tracks.stdout.split() == ["video", "audio"]


    frame = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(output), "-frames:v", "1",
         "-threads", "1", "-c:v", "png", "-f", "image2pipe", "-"],
        check=True, capture_output=True, timeout=10,
    )
    with Image.open(BytesIO(frame.stdout)) as im:
        patch = im.convert("RGB").crop((16, 16, 35, 35))
        colors = (patch.getpixel((x, y)) for x in range(patch.width) for y in range(patch.height))
        assert any(red > blue for red, _, blue in colors)
