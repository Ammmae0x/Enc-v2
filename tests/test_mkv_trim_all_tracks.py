"""A lossless Matroska cut preserves its selectable language tracks."""

import shutil
import subprocess

import pytest

from bot.utils import media_profile, sample_utils


@pytest.mark.asyncio
async def test_lossless_mkv_trim_preserves_all_audio_and_subtitle_languages(tmp_path):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools not installed")
    text = tmp_path / "sub.srt"
    text.write_text("1\n00:00:00,100 --> 00:00:01,500\nHello\n", encoding="utf-8")
    src = tmp_path / "source.mkv"
    subprocess.run(
        [
            "ffmpeg", "-v", "error",
            "-f", "lavfi", "-i", "testsrc2=s=64x64:d=3",
            "-f", "lavfi", "-i", "sine=d=3", "-i", str(text),
            "-map", "0:v", "-map", "1:a", "-map", "1:a", "-map", "2:s", "-map", "2:s",
            "-metadata:s:a:0", "language=jpn", "-metadata:s:a:1", "language=eng",
            "-metadata:s:s:0", "language=eng", "-metadata:s:s:1", "language=ara",
            "-disposition:s:1", "forced",
            "-c:v", "libx264", "-threads", "1", "-c:a", "aac", "-c:s", "srt", str(src),
        ],
        check=True, timeout=20,
    )
    clip = await sample_utils.run_trim_clip(
        str(src), str(tmp_path / "trimmed"), 0, 2, out_filename="clip.mkv",
    )
    meta = await media_profile.probe_media_profile(clip, raise_on_error=True)

    assert [s["tags"]["language"] for s in meta["audio_streams"]] == ["jpn", "eng"]
    assert [s["tags"]["language"] for s in meta["subtitle_streams"]] == ["eng", "ara"]
    assert meta["subtitle_streams"][1]["disposition"]["forced"] == 1
