"""Dashboard preview must use the primary video instead of FFmpeg's largest stream."""

import asyncio
import shutil
import subprocess
from io import BytesIO
from types import SimpleNamespace

import pytest
from PIL import Image

from bot.utils import media_sampling
from bot.web import media


@pytest.mark.parametrize("preview", ["dashboard", "quality-report"])
async def test_preview_uses_first_picture_even_when_next_track_is_larger(tmp_path, preview):
    if not shutil.which("ffmpeg"):
        pytest.skip("FFmpeg is not installed")
    source = tmp_path / "angles.mkv"
    await asyncio.to_thread(
        subprocess.run,
        ["ffmpeg", "-v", "error",
         "-f", "lavfi", "-i", "color=red:s=64x64:d=1",
         "-f", "lavfi", "-i", "color=blue:s=192x128:d=1",
         "-map", "0:v", "-map", "1:v", "-disposition:v:0", "0", "-disposition:v:1", "0",
         "-c:v", "libx264", "-threads", "1", str(source)],
        check=True, timeout=20,
    )
    if preview == "dashboard":
        result = Image.open(BytesIO(await media.frame(str(source), 0.25)))
    else:
        result = await media_sampling.frame(str(source), 0.25, tmp_path / "frame.jpg")
    with result as frame, frame.convert("RGB") as rgb:
        red, _, blue = rgb.getpixel((10, 10))
    assert red > 150 and blue < 60


async def test_live_preview_does_not_seek_ahead_of_fractional_progress(tmp_path, monkeypatch):
    if not shutil.which("ffmpeg"):
        pytest.skip("FFmpeg is not installed")
    source = tmp_path / "short.mp4"
    await asyncio.to_thread(
        subprocess.run,
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=red:s=64x64:d=1",
         "-c:v", "libx264", "-threads", "1", str(source)],
        check=True, timeout=20,
    )
    encoder = SimpleNamespace(
        _input_file=str(source),
        _progress_state=SimpleNamespace(get_processed_seconds=lambda: 0.96),
    )
    monkeypatch.setattr(media, "get_all_active_encoders", lambda: [encoder])
    monkeypatch.setattr(media, "preview_cache", None)
    monkeypatch.setattr(media, "frame_lock", asyncio.Lock())

    response = await media.preview(SimpleNamespace(query={}))
    assert response.headers["X-Frame-Seconds"] == "0"
    with Image.open(BytesIO(response.body)) as image:
        image.verify()
