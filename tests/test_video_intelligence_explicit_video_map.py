"""Smart stream policies must use the video the user's preset actually maps."""
import asyncio
import shutil
import subprocess
from unittest.mock import AsyncMock, Mock

import pytest

from bot.utils import intel_settings, video_intel
from bot.utils.media_profile import probe_media_profile


@pytest.fixture
def two_video_source(tmp_path):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg required")
    source = tmp_path / "multi.mkv"
    subprocess.run([
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=red:s=64x48:r=60:d=1",
        "-f", "lavfi", "-i", "color=blue:s=64x48:r=24:d=1",
        "-map", "0:v", "-map", "1:v",
        "-filter:v:0", "setparams=color_primaries=bt709:color_trc=bt709:colorspace=bt709",
        "-filter:v:1", "setsar=2/1,setparams=color_primaries=smpte170m:color_trc=smpte170m:colorspace=smpte170m",
        "-c:v", "libx264", "-threads", "1",
        str(source),
    ], check=True, timeout=20)
    return source


@pytest.mark.parametrize("mapping", ["0:1", "0:v:1", "0:V:1"])
async def test_sar_fps_and_color_follow_selected_second_video(two_video_source, tmp_path, mapping):
    src = str(two_video_source)
    profile = await probe_media_profile(src, raise_on_error=True)
    assert profile["fps"] == 60 and profile["video_streams"][1]["sample_aspect_ratio"] == "2:1"
    assert profile["video_streams"][1]["color_primaries"] == "smpte170m"
    out = str(tmp_path / "out.mkv")
    config = dict(intel_settings.DEFAULTS, auto_rotation_fix=True, smart_fps_cap=True,
                  smart_fps_max=30, preserve_color_tags=True, content_classifier_mode="off")
    cmd = video_intel.transform(
        ["ffmpeg", "-v", "error", "-i", src, "-map", mapping,
         "-c:v", "libx264", "-threads", "1", out], out, profile, config, {},
    )
    await asyncio.to_thread(subprocess.run, cmd, check=True, timeout=20)
    result = await probe_media_profile(out, raise_on_error=True)
    assert (result["width"], result["height"]) == (128, 48)
    assert result["video_streams"][0]["sample_aspect_ratio"] == "1:1"
    assert result["fps"] == 24
    assert result["color_primaries"] == "smpte170m"
    assert result["color_transfer"] == "smpte170m"
    assert result["color_space"] == "smpte170m"


async def test_alternate_video_never_samples_primary_only_policies(two_video_source, tmp_path, monkeypatch):
    src = str(two_video_source)
    profile = await probe_media_profile(src, raise_on_error=True)
    monkeypatch.setattr(video_intel, "probe_media_profile", AsyncMock(return_value=profile))
    idet = AsyncMock(return_value=False)
    edges = AsyncMock(return_value=(1, 1))
    crf = AsyncMock(return_value=-1)
    monkeypatch.setattr(video_intel.sampling, "idet", idet)
    monkeypatch.setattr(video_intel.sampling, "edges", edges)
    monkeypatch.setattr(video_intel.sampling, "crf_delta", crf)
    settings = dict(intel_settings.DEFAULTS, auto_deinterlace=True,
                    auto_edge_trim=True, sample_crf_tuner=True,
                    content_classifier_mode="off")
    out = str(tmp_path / "out.mkv")
    info = {}
    await video_intel.prepare(
        ["ffmpeg", "-i", src, "-map", "0:v:1", "-c:v", "libx264", "-crf", "23", out],
        src, out, "clip", settings, info,
    )
    assert idet.await_args.kwargs["video_map"] == "0:v:1"
    edges.assert_not_awaited()
    crf.assert_not_awaited()


def test_video_map_ordinals_distinguish_cover_art_and_ambiguous_maps():
    from bot.utils.media_profile import parse_ffprobe_payload

    profile = parse_ffprobe_payload({"streams": [
        {"index": 0, "codec_type": "video", "disposition": {"attached_pic": 1}},
        {"index": 1, "codec_type": "audio"},
        {"index": 2, "codec_type": "video"},
        {"index": 3, "codec_type": "video"},
    ]}, "video.mkv")
    for spec in ("0:3", "0:v:2", "0:V:1"):
        stream, selected = video_intel._explicit_single_video(["-map", spec, "-map", "0:a?"], profile)
        assert stream["index"] == 3 and selected == spec
    for args in (
        ["-map", "0:v:0"], ["-map", "0:v"],
        ["-map", "0:V:0", "-map", "0:V:1"], ["-map", "[out]"],
        ["-map", "0"], ["-map", "1:0"],
    ):
        assert video_intel._explicit_single_video(args, profile) is None
    legacy = {"streams": 123, "video_streams": profile["video_streams"]}
    selected, _ = video_intel._explicit_single_video(["-map", "0:V:1"], legacy)
    assert selected["index"] == 3


async def test_alternate_mapping_does_not_use_primary_low_bitrate_bypass(two_video_source, tmp_path, monkeypatch):
    src = str(two_video_source)
    profile = await probe_media_profile(src, raise_on_error=True)
    low_rate = Mock(return_value=True)
    monkeypatch.setattr(video_intel, "low_rate", low_rate)
    out = str(tmp_path / "out.mkv")
    config = dict(intel_settings.DEFAULTS, smart_low_bitrate_bypass=True,
                  auto_rotation_fix=False, smart_fps_cap=False, preserve_color_tags=False,
                  content_classifier_mode="off")
    cmd = ["ffmpeg", "-i", src, "-map", "0:v:1", "-c:v", "libx264", out]
    result = video_intel.transform(cmd, out, profile, config, {})
    assert result[result.index("-c:v")+1] == "libx264"
    low_rate.assert_not_called()
