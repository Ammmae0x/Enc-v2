"""Direct-source media probing must distinguish video streams from cover art."""

import asyncio
import shutil
import subprocess
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from bot.utils import media_profile, sample_utils


@pytest.mark.parametrize("with_video", [True, False])
async def test_probe_direct_source_ignores_attached_cover(monkeypatch, with_video):
    cover = {
        "index": 0, "codec_type": "video", "codec_name": "mjpeg",
        "width": 900, "height": 900, "duration": "12",
        "disposition": {"attached_pic": 1},
    }
    audio = {"index": 1, "codec_type": "audio", "codec_name": "aac", "duration": "30"}
    video = {
        "index": 2, "codec_type": "video", "codec_name": "h264",
        "width": 1920, "height": 1080, "duration": "25",
        "disposition": {"attached_pic": 0},
    }
    streams = [cover, audio] + ([video] if with_video else [])
    monkeypatch.setattr(
        sample_utils, "run_ffprobe_json", AsyncMock(return_value={"streams": streams})
    )
    profile = await sample_utils.probe_media_details("https://example.invalid/media.mp4")
    assert profile["streams"] == streams
    assert profile["video_streams"] == ([video] if with_video else [])
    assert (profile["width"], profile["height"], profile["vcodec"]) == (
        (1920, 1080, "h264") if with_video else (0, 0, None)
    )
    assert profile["duration"] == (25 if with_video else 30)



async def test_probe_fallback_keeps_audio_with_a_real_mp4_cover(tmp_path, monkeypatch):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools are not installed")
    cover = tmp_path / "cover.jpg"
    with Image.new("RGB", (48, 48), "red") as image:
        image.save(cover)
    source = tmp_path / "sound.mp4"
    await asyncio.to_thread(
        subprocess.run,
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=duration=1",
         "-i", str(cover), "-map", "0:a", "-map", "1:v", "-c:a", "aac",
         "-c:v", "copy", "-disposition:v:0", "attached_pic", str(source)],
        check=True, timeout=20,
    )
    monkeypatch.setattr(media_profile, "probe_media_profile", AsyncMock(return_value={}))
    profile = await sample_utils.probe_media_details(str(source))
    assert any(s.get("disposition", {}).get("attached_pic") for s in profile["streams"])
    assert profile["has_audio"] is True
    assert profile["duration"] == pytest.approx(1.0)
    assert profile["video_streams"] == []
    assert profile["vcodec"] is None
