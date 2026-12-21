"""Native MP4 stream-copy cuts retain all MP4-compatible language tracks."""

import shutil
import subprocess

import pytest

from bot.utils import media_profile, sample_utils


@pytest.mark.asyncio
async def test_lossless_mp4_cut_keeps_both_audio_and_caption_languages(tmp_path):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools not installed")
    text = tmp_path / "sub.srt"
    text.write_text("1\n00:00:00,100 --> 00:00:01,500\nHello\n", encoding="utf-8")
    src = tmp_path / "source.mp4"
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=64x64:d=3",
            "-f", "lavfi", "-i", "sine=d=3", "-i", str(text),
            "-map", "0:v", "-map", "1:a", "-map", "1:a", "-map", "2:s", "-map", "2:s",
            "-metadata:s:a:0", "language=jpn", "-metadata:s:a:1", "language=eng",
            "-metadata:s:s:0", "language=eng", "-metadata:s:s:1", "language=fra",
            "-c:v", "libx264", "-threads", "1", "-c:a", "aac", "-c:s", "mov_text", str(src),
        ],
        check=True,
        timeout=20,
    )
    clip = await sample_utils.run_trim_clip(str(src), str(tmp_path / "trimmed"), 0, 2, out_filename="cut.mp4")
    profile = await media_profile.probe_media_profile(clip, raise_on_error=True)
    assert [s["tags"]["language"] for s in profile["audio_streams"]] == ["jpn", "eng"]
    assert [s["tags"]["language"] for s in profile["subtitle_streams"]] == ["eng", "fra"]


def test_foreign_container_is_not_mapped_as_a_native_mp4_remux():
    argv = sample_utils.build_trim_ffmpeg_args("input.mov", "cut.mp4", 0, 2)
    assert "0:a:0?" in argv and "0:s:0?" in argv
