"""Image watermarks must filter the video track selected by the preset."""

import json
import shutil
import subprocess
from io import BytesIO

import pytest
from PIL import Image

from bot.utils.watermark_utils import apply_watermark_to_ffmpeg_cmd


@pytest.mark.parametrize("video_map", ["0:v:1", "0:1"])
def test_image_watermark_does_not_replace_an_explicitly_selected_angle(tmp_path, monkeypatch, video_map):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools not installed")
    source = tmp_path / "two.mkv"
    subprocess.run(
        [
            "ffmpeg", "-v", "error",
            "-f", "lavfi", "-i", "color=blue:s=128x96:r=12:d=1",
            "-f", "lavfi", "-i", "color=green:s=128x96:r=12:d=1",
            "-map", "0:v", "-map", "1:v", "-c:v", "libx264", "-threads", "1", str(source),
        ],
        check=True, timeout=20,
    )
    monkeypatch.chdir(tmp_path)
    logo = tmp_path / "fonts" / "logo.png"
    logo.parent.mkdir(exist_ok=True)
    with Image.new("RGBA", (24, 24), (255, 0, 0, 255)) as image:
        image.save(logo)
    out = tmp_path / "result.mkv"
    args, note = apply_watermark_to_ffmpeg_cmd(
        ["ffmpeg", "-v", "error", "-i", str(source), "-map", video_map,
         "-c:v", "libx264", "-filter_complex_threads", "1", "-threads", "1", str(out)],
        {"mode": "image", "image_path": str(logo), "position": "top-left", "opacity": 1},
        profile={"video_streams": [{"index": 0}, {"index": 1}]},
    )
    assert note
    subprocess.run(args, check=True, timeout=20)
    tracks = subprocess.check_output(
        ["ffprobe", "-v", "error", "-show_entries", "stream=codec_type", "-of", "json", str(out)],
        timeout=10,
    )
    assert [s["codec_type"] for s in json.loads(tracks)["streams"]] == ["video"]
    frame = subprocess.check_output(
        ["ffmpeg", "-v", "error", "-i", str(out), "-frames:v", "1",
         "-threads", "1", "-c:v", "png", "-f", "image2pipe", "-"],
        timeout=10,
    )
    with Image.open(BytesIO(frame)) as image:
        red, green, blue = image.convert("RGB").getpixel((100, 72))
        assert green > max(red, blue)


def test_image_watermark_leaves_multiple_explicit_video_outputs_unchanged(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    logo = tmp_path / "fonts" / "logo.png"
    logo.parent.mkdir(exist_ok=True)
    with Image.new("RGBA", (12, 12), (255, 0, 0, 255)) as image:
        image.save(logo)
    command = ["ffmpeg", "-i", "two.mkv", "-map", "0:v:0",
               "-map", "0:v:1", "-c:v", "libx264", "out.mkv"]
    args, note = apply_watermark_to_ffmpeg_cmd(
        command, {"mode": "image", "image_path": str(logo)},
        profile={"video_streams": [{"index": 0}, {"index": 1}]},
    )
    assert args == command and note is None
