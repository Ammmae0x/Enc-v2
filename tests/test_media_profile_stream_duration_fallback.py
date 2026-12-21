"""Missing container duration must not let a short first stream cut off a video."""

import shutil
import subprocess

import pytest

from bot.utils import media_profile


@pytest.mark.asyncio
async def test_mkv_without_container_duration_uses_longest_media_stream(tmp_path):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools not installed")
    source = tmp_path / "audio_first.mkv"
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:d=1",
            "-f", "lavfi", "-i", "color=blue:s=64x64:r=12:d=3",
            "-map", "0:a", "-map", "1:v", "-c:a", "aac", "-c:v", "libx264",
            "-threads", "1", "-metadata:s:a:0", "DURATION-eng=00:00:01.000",
            "-metadata:s:v:0", "DURATION-eng=00:00:03.000", "-live", "1", str(source),
        ],
        check=True,
        timeout=20,
    )
    profile = await media_profile.probe_media_profile(str(source), raise_on_error=True)
    assert profile["streams"][0]["codec_type"] == "audio"
    assert profile["duration"] == pytest.approx(3.0)


def test_duration_fallback_ignores_subtitle_and_cover_when_media_duration_is_known():
    payload = {"streams": [
        {"codec_type": "subtitle", "duration": "10"},
        {"codec_type": "video", "duration": "12", "disposition": {"attached_pic": 1}},
        {"codec_type": "video", "duration": "3"},
        {"codec_type": "audio", "duration": "2"},
    ]}
    assert media_profile.parse_ffprobe_payload(payload, "video.mkv")["duration"] == 3
    payload["format"] = {"duration": "4"}
    assert media_profile.parse_ffprobe_payload(payload, "video.mkv")["duration"] == 4
