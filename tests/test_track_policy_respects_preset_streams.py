"""Track policies refine explicitly selected stream types rather than adding them."""

import shutil

import pytest

from bot.utils import intel_settings, media_profile, media_sampling, video_intel


@pytest.mark.parametrize("include_audio", [False, True])
async def test_language_and_hygiene_preserve_explicit_stream_types(tmp_path, include_audio):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools not installed")
    src = str(tmp_path / "input.mkv")
    out = str(tmp_path / "output.mkv")
    subtitle = tmp_path / "sample.srt"
    subtitle.write_text("1\n00:00:00,000 --> 00:00:01,000\nSample\n", encoding="utf-8")
    await media_sampling.run(
        "-f", "lavfi", "-i", "testsrc2=s=128x96:r=12:d=1",
        "-f", "lavfi", "-i", "sine=d=1",
        "-i", subtitle, "-map", "0:v", "-map", "1:a", "-map", "2:s",
        "-metadata:s:a:0", "language=eng", "-metadata:s:s:0", "language=eng",
        "-c:v", "libx264", "-threads", "1", "-c:a", "aac", "-c:s", "srt", src,
    )
    profile = await media_profile.probe_media_profile(src)
    maps = ["-map", "0:v:0"]
    if include_audio:
        maps += ["-map", "0:a"]
    args = video_intel.tracks(
        ["-i", src, *maps, "-c", "copy"],
        profile,
        dict(intel_settings.DEFAULTS, audio_lang_filter="eng", subtitle_hygiene=True),
        ".mkv",
    )
    await media_sampling.run(*args, out)
    result = await media_profile.probe_media_profile(out)
    assert result["has_video"]
    assert result["has_audio"] is include_audio
    assert result["subtitle_streams"] == []
