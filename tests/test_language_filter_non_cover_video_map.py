"""Standard FFmpeg V stream maps do not disable audio language filtering."""

import shutil

import pytest

from bot.utils import intel_settings, media_profile, media_sampling, video_intel


@pytest.mark.parametrize("picture_map", ["0:V", "0:V:0"])
async def test_audio_filter_works_with_explicit_non_cover_video_map(tmp_path, picture_map):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools not installed")
    src = str(tmp_path / "source.mkv")
    out = str(tmp_path / "output.mkv")
    await media_sampling.run(
        "-f", "lavfi", "-i", "testsrc2=s=64x64:r=12:d=1",
        "-f", "lavfi", "-i", "sine=d=1", "-map", "0:v", "-map", "1:a", "-map", "1:a",
        "-metadata:s:a:0", "language=eng", "-metadata:s:a:1", "language=jpn",
        "-c:v", "libx264", "-threads", 1, "-c:a", "aac", src,
    )
    profile = await media_profile.probe_media_profile(src)
    args = video_intel.tracks(
        ["-i", src, "-map", picture_map, "-map", "0:a?", "-c", "copy"],
        profile, dict(intel_settings.DEFAULTS, audio_lang_filter="jpn"), ".mkv",
    )
    await media_sampling.run(*args, out)
    result = await media_profile.probe_media_profile(out)
    assert result["has_video"]
    assert [stream["tags"]["language"] for stream in result["audio_streams"]] == ["jpn"]
