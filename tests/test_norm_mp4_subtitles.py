"""Normalizing an MP4 into MKV keeps its embedded text subtitles."""

import shutil
import subprocess

import pytest

from bot.utils import audio_utils, media_profile


@pytest.mark.asyncio
@pytest.mark.parametrize(("codec", "subtitle_codec"), [("flac", "ass"), ("aac", "mov_text")])
async def test_norm_preserves_mp4_text_subtitles(tmp_path, codec, subtitle_codec):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools not installed")
    subs = tmp_path / "dialogue.srt"
    subs.write_text("1\n00:00:00,100 --> 00:00:02,000\n<i>Keep this dialogue.</i>\n", encoding="utf-8")
    original = tmp_path / "original.mp4"
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=blue:s=64x64:d=3",
            "-f", "lavfi", "-i", "sine=440:duration=3", "-i", str(subs),
            "-map", "0:v", "-map", "1:a", "-map", "2:s", "-threads", "1",
            "-c:v", "libx264", "-c:a", "aac", "-c:s", "mov_text",
            "-metadata:s:s:0", "language=eng", str(original),
        ],
        check=True,
        timeout=25,
    )
    out, _ = await audio_utils.normalize_audio_remux(
        str(original), str(tmp_path / "normalized"), audio_utils.NormOptions(codec=codec),
        timeout=30,
    )
    profile = await media_profile.probe_media_profile(out, raise_on_error=True)
    assert profile["audio_streams"][0]["codec_name"] == codec
    assert profile["subtitle_tracks"][0]["codec_name"] == subtitle_codec
    assert profile["subtitle_tracks"][0]["language"] == "eng"
    decoded = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", out, "-map", "0:s:0", "-f", "srt", "-"],
        capture_output=True, text=True, check=True, timeout=10,
    )
    assert "Keep this dialogue." in decoded.stdout
