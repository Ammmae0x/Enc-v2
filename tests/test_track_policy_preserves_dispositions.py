"""Choosing default languages must not erase other track dispositions."""

import shutil
import subprocess

import pytest

from bot.utils.media_profile import probe_media_profile
from bot.utils.track_utils import build_map_from_track_policy


@pytest.mark.asyncio
async def test_default_language_preserves_forced_and_accessibility_flags(tmp_path):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools not installed")
    text = tmp_path / "caption.srt"
    text.write_text("1\n00:00:00,000 --> 00:00:00,900\nHello\n", encoding="utf-8")
    src = tmp_path / "source.mkv"
    out = tmp_path / "output.mkv"
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=64x64:d=1",
            "-f", "lavfi", "-i", "sine=d=1", "-i", str(text),
            "-map", "0:v", "-map", "1:a", "-map", "1:a", "-map", "2:s", "-map", "2:s",
            "-metadata:s:a:0", "language=eng", "-metadata:s:a:1", "language=jpn",
            "-metadata:s:s:0", "language=eng", "-metadata:s:s:1", "language=jpn",
            "-disposition:a:0", "default+hearing_impaired", "-disposition:a:1", "original",
            "-disposition:s:0", "default+forced", "-disposition:s:1", "hearing_impaired",
            "-c:v", "libx264", "-threads", "1", "-c:a", "aac", "-c:s", "srt", str(src),
        ],
        check=True,
        timeout=20,
    )
    inputs = await probe_media_profile(src)
    policy = {"enabled": True, "default_audio_lang": "jpn", "default_sub_lang": "jpn"}
    maps, _ = build_map_from_track_policy(inputs, policy)
    subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(src), *maps, "-c", "copy", str(out)],
        check=True,
        timeout=20,
    )
    output = await probe_media_profile(out)
    audio = output["audio_streams"]
    subtitles = output["subtitle_streams"]
    assert [a["tags"]["language"] for a in audio] == ["jpn", "eng"]
    assert [s["tags"]["language"] for s in subtitles] == ["jpn", "eng"]
    assert [a["disposition"]["default"] for a in audio] == [1, 0]
    assert [s["disposition"]["default"] for s in subtitles] == [1, 0]
    assert audio[0]["disposition"]["original"] == audio[1]["disposition"]["hearing_impaired"] == 1
    assert subtitles[0]["disposition"]["hearing_impaired"] == subtitles[1]["disposition"]["forced"] == 1
