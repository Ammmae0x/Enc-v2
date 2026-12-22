"""Live preview should hold an in-bounds picture during a trailing audio-only interval."""
import asyncio
import shutil
import subprocess
from io import BytesIO
from types import SimpleNamespace

import pytest
from PIL import Image

from bot.utils.media_profile import probe_media_profile, visual_track_seek_window
from bot.web import media


@pytest.mark.parametrize("delay", [0, 2])
async def test_live_preview_holds_a_valid_picture_after_video_ends(tmp_path, monkeypatch, delay):
    if not shutil.which("ffmpeg"):
        pytest.skip("FFmpeg required")
    source = tmp_path / "audio-tail.mkv"
    await asyncio.to_thread(subprocess.run, [
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=duration=5",
        "-itsoffset", str(delay), "-f", "lavfi", "-i", "color=red:s=64x64:r=5:d=1",
        "-map", "0:a", "-map", "1:v", "-c:a", "pcm_s16le", "-c:v", "libx264", "-threads", "1", str(source),
    ], check=True, timeout=20)
    profile = await probe_media_profile(str(source))
    start, duration = visual_track_seek_window(profile)
    assert duration > 0 and start + duration < 3.5
    encoder = SimpleNamespace(_input_file=str(source), _progress_state=SimpleNamespace(get_processed_seconds=lambda: 3.5))
    monkeypatch.setattr(media, "get_all_active_encoders", lambda: [encoder])
    monkeypatch.setattr(media, "preview_cache", None)
    monkeypatch.setattr(media, "frame_lock", asyncio.Lock())
    real_frame = media.frame
    calls = []

    async def counted(path, seconds):
        calls.append(seconds)
        return await real_frame(path, seconds)

    monkeypatch.setattr(media, "frame", counted)
    response = await media.preview(SimpleNamespace(query={}))
    seek = float(response.headers["X-Frame-Seconds"])
    assert start <= seek < start + duration
    assert seek < 3.5
    with Image.open(BytesIO(response.body)) as image, image.convert("RGB") as rgb:
        red, _, blue = rgb.getpixel((10, 10))
        assert red > 150 and blue < 60
    encoder._progress_state.get_processed_seconds = lambda: 4.5
    cached = await media.preview(SimpleNamespace(query={}))
    assert cached.headers["X-Frame-Seconds"] == response.headers["X-Frame-Seconds"]
    assert cached.body == response.body
    assert calls == [seek]
