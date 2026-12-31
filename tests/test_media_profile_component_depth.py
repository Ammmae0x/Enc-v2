"""MediaProfile must not treat known high-component-depth FFmpeg formats as 8-bit."""
import pytest

from bot.utils.media_profile import parse_ffprobe_payload


def profile(pix_fmt, depth=None):
    raw = {"index": 0, "codec_type": "video", "codec_name": "hevc",
           "width": 1920, "height": 1080, "avg_frame_rate": "30/1", "duration": "60"}
    if pix_fmt is not None:
        raw["pix_fmt"] = pix_fmt
    if depth is not None:
        raw["bits_per_raw_sample"] = depth
    return parse_ffprobe_payload({"format": {"duration": "60"}, "streams": [raw]}, "neutral.mkv")


@pytest.mark.parametrize(("pix_fmt", "expected"), [
    ("yuv420p9le", 9), ("yuv420p10le", 10), ("yuv420p12be", 12),
    ("yuv422p14le", 14), ("yuv444p16le", 16), ("p010le", 10), ("p016le", 16),
    ("nv20le", 10), ("rgb48be", 16), ("rgba64le", 16), ("ayuv64le", 16),
    ("xv36le", 12), ("gray16le", 16), ("yuv444p10msble", 10),
    ("gbrpf32le", 32), ("rgba128le", 32), ("gray32be", 32),
    ("yuv420p", 8), ("nv12", 8), ("nv16", 8), ("rgb24", 8),
    ("bayer_bggr16le", 8), (None, 0),
])
def test_explicit_ffmpeg_component_depth_inference(pix_fmt, expected):
    assert profile(pix_fmt)["bit_depth"] == expected


def test_explicit_raw_sample_precision_is_preserved():
    assert profile("yuv420p", "10")["bit_depth"] == 10
    assert profile("yuv420p9le", "0")["bit_depth"] == 9
