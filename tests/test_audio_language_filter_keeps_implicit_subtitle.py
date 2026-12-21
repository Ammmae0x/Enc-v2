"""Selecting an audio language should not silently remove the sole text subtitle."""

import shutil

import pytest

from bot.utils import intel_settings, media_profile, media_sampling, video_intel


@pytest.mark.parametrize("override", ["implicit", "no_subtitles", "explicit_audio_video", "later_subtitle_policy"])
async def test_audio_language_filter_keeps_implicitly_selected_mkv_text_track(tmp_path, override):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools not installed")
    src = str(tmp_path / "source.mkv")
    subtitle = tmp_path / "caption.srt"
    subtitle.write_text("1\n00:00:00,000 --> 00:00:00,800\nSubtitle\n", encoding="utf-8")
    await media_sampling.run(
        "-f", "lavfi", "-i", "color=red:s=64x64:d=1",
        "-f", "lavfi", "-i", "sine=d=1", "-i", str(subtitle),
        "-map", "0:v", "-map", "1:a", "-map", "1:a", "-map", "2:s",
        "-metadata:s:a:0", "language=eng", "-metadata:s:a:1", "language=jpn",
        "-metadata:s:s:0", "language=ara", "-c:v", "ffv1", "-c:a", "pcm_s16le", "-c:s", "srt", src,
    )
    baseline = str(tmp_path / "baseline.mkv")
    await media_sampling.run("-i", src, "-c", "copy", baseline)
    assert len((await media_profile.probe_media_profile(baseline))["subtitle_streams"]) == 1

    profile = await media_profile.probe_media_profile(src)
    flags = {"implicit": [], "no_subtitles": ["-sn"], "explicit_audio_video": ["-map", "0:V:0", "-map", "0:a"], "later_subtitle_policy": []}[override]
    args = video_intel.tracks(
        ["-i", src, *flags, "-c", "copy"],
        profile, dict(intel_settings.DEFAULTS, audio_lang_filter="jpn", subtitle_hygiene=False), ".mkv",
        preserve_implicit_subtitles=override != "later_subtitle_policy",
    )
    out = str(tmp_path / "result.mkv")
    await media_sampling.run(*args, out)
    result = await media_profile.probe_media_profile(out)
    assert [st["tags"]["language"] for st in result["audio_streams"]] == ["jpn"]
    assert [st["tags"]["language"] for st in result["subtitle_streams"]] == (["ara"] if override == "implicit" else [])
