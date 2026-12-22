"""Smart policies must not change FFmpeg automatic video selection."""
import asyncio
import shutil
import subprocess

import pytest

from bot.utils import intel_settings, video_intel
from bot.utils.media_profile import probe_media_profile


@pytest.mark.parametrize("first_size,second_size,default_second", [
    ("96x64", "64x48", True),
    ("64x48", "96x64", False),
])
@pytest.mark.parametrize("language_filter", ["", "eng"])
async def test_implicit_stream_and_audio_policy(first_size, second_size, default_second,
                                                language_filter, tmp_path):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg required")
    src = str(tmp_path / "source.mkv")
    out = str(tmp_path / "output.mkv")
    subprocess.run([
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"color=red:s={first_size}:r=60:d=1",
        "-f", "lavfi", "-i", f"color=blue:s={second_size}:r=24:d=1",
        "-f", "lavfi", "-i", "sine=frequency=400:duration=1",
        "-map", "0:v", "-map", "1:v", "-map", "2:a",
        "-filter:v:0", "setparams=color_primaries=bt709:color_trc=bt709:colorspace=bt709",
        "-filter:v:1", "setsar=2/1,setparams=color_primaries=smpte170m:color_trc=smpte170m:colorspace=smpte170m",
        "-disposition:v:0", "0", "-disposition:v:1", "default" if default_second else "0",
        "-metadata:s:a:0", "language=eng",
        "-c:v", "libx264", "-c:a", "aac", "-threads", "1", src,
    ], check=True, timeout=20)
    profile = await probe_media_profile(src, raise_on_error=True)
    assert profile["fps"] == 60
    baseline = str(tmp_path / "raw.mkv")
    plain = ["ffmpeg", "-v", "error", "-i", src, "-c:v", "libx264", "-threads", "1"]
    await asyncio.to_thread(subprocess.run, plain + [baseline], check=True, timeout=20)
    selected = await probe_media_profile(baseline, raise_on_error=True)
    assert selected["fps"] == 24 and selected["color_primaries"] == "smpte170m"
    config = dict(intel_settings.DEFAULTS, auto_rotation_fix=True, smart_fps_cap=True,
                  smart_fps_max=30, preserve_color_tags=True, content_classifier_mode="off",
                  audio_lang_filter=language_filter)
    cmd = video_intel.transform(plain + [out], out, profile, config, {})
    await asyncio.to_thread(subprocess.run, cmd, check=True, timeout=20)
    result = await probe_media_profile(out, raise_on_error=True)
    width, height = map(int, second_size.split("x"))
    assert (result["width"], result["height"]) == (width * 2, height)
    assert result["fps"] == 24
    assert result["video_streams"][0]["sample_aspect_ratio"] == "1:1"
    assert result["color_primaries"] == "smpte170m"
    assert result["color_space"] == "smpte170m"
    assert result["audio_streams"][0]["tags"]["language"] == "eng"


def test_implicit_selection_declines_ambiguity_and_explicit_commands():
    def video(index, width, height, default=0, picture=0):
        return dict(index=index, codec_type="video", width=width, height=height,
                    disposition={"default": default, "attached_pic": picture})

    cmd = ["ffmpeg", "-i", "source"]
    first = video(1, 64, 48)
    equal = video(2, 64, 48)
    larger = video(2, 96, 64)
    assert video_intel._implicit_source_video(cmd, {"video_streams": [first, equal]}) is None
    assert video_intel._implicit_source_video(cmd, {"video_streams": [first, larger]}) == (larger, "0:2")
    assert video_intel._implicit_source_video(cmd, {"video_streams": [first, video(2, 0, 0)]}) is None
    both_defaults = [video(1, 64, 48, 1), video(2, 96, 64, 1)]
    assert video_intel._implicit_source_video(cmd, {"video_streams": both_defaults}) is None
    for extra in (["-map", "0:v:0"], ["-vn"], ["-filter_complex", "foo"], ["-i", "other"]):
        assert video_intel._implicit_source_video(cmd + extra, {"video_streams": [first, larger]}) is None
    cover = video(0, 256, 256, 1, 1)
    assert video_intel._implicit_source_video(cmd, {"video_streams": [cover, first]}) == (first, "0:1")
