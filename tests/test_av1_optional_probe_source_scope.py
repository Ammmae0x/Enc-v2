"""Do not use underestimated measured floors for conflicting source metadata."""
import pytest

from bot.utils.av1_probe_admission import av1_probe_memory_floor
from bot.utils.media_profile import parse_ffprobe_payload

CMD = [
    "ffmpeg", "-i", "neutral.mkv", "-vf",
    "scale=-2:'trunc(min(720,ih)/2)*2':flags=lanczos",
    "-c:v", "libsvtav1", "-map", "0:V:0", "out.mkv",
]
PROFILE = {"width": 1920, "height": 1080, "vcodec": "h264", "pix_fmt": "yuv420p",
           "bit_depth": 8, "fps": 30}
RAW = {"width": 1920, "height": 1080, "codec_name": "h264", "pix_fmt": "yuv420p",
       "bits_per_raw_sample": "8"}
UHD10 = {"width": 3840, "height": 2160, "codec_name": "hevc",
         "pix_fmt": "yuv420p10le", "bits_per_raw_sample": "10"}


@pytest.mark.parametrize("raw", [
    UHD10, {"width": 3840}, {"codec_name": "hevc"}, {"pix_fmt": "yuv420p10le"},
    {"bits_per_raw_sample": "10"}, {"disposition": {"attached_pic": 1}},
])
def test_conflicting_raw_source_cannot_win_lower_av1_probe_floor(raw):
    source = dict(PROFILE, video_streams=[dict(RAW, **raw)])
    with pytest.raises(RuntimeError, match="conflicting source metadata"):
        av1_probe_memory_floor(CMD, source)


def test_valid_and_unknown_raw_metadata_retain_measured_probe_floors():
    mib = 1024**2
    assert av1_probe_memory_floor(CMD, dict(PROFILE, video_streams=[RAW])) == 512 * mib
    assert av1_probe_memory_floor(CMD, PROFILE) == 512 * mib
    # Native 60fps probe coverage is independent of the full-length retry gate.
    sixty = dict(PROFILE, fps=60, video_streams=[dict(RAW, r_frame_rate="60/1", avg_frame_rate="60/1")])
    assert av1_probe_memory_floor(CMD, sixty) == 512 * mib
    source = dict(PROFILE, width=3840, height=2160, vcodec="hevc",
                  pix_fmt="yuv420p10le", bit_depth=10, video_streams=[UHD10])
    assert av1_probe_memory_floor(CMD, source) == 768 * mib

def _rotated_profile(rotation):
    raw = dict(RAW, index=0, codec_type="video", field_order="progressive",
               sample_aspect_ratio="1:1", duration="60", avg_frame_rate="30/1",
               r_frame_rate="30/1", side_data_list=[{"rotation": rotation}])
    return parse_ffprobe_payload({"format": {"duration": "60"}, "streams": [raw]}, "neutral.mkv")


@pytest.mark.parametrize("rotation", [90, -90, 270])
def test_real_parser_display_dimensions_are_not_raw_metadata_conflicts(rotation):
    profile = _rotated_profile(rotation)
    assert (profile["width"], profile["height"]) == (1080, 1920)
    assert (profile["video_streams"][0]["width"], profile["video_streams"][0]["height"]) == (1920, 1080)
    assert av1_probe_memory_floor(CMD, profile) == 512 * 1024**2
    # A truly conflicting coded dimension must still reject.
    profile["video_streams"][0]["width"] = 3840
    with pytest.raises(RuntimeError, match="conflicting source metadata"):
        av1_probe_memory_floor(CMD, profile)


@pytest.mark.parametrize(("rotation", "extra"), [
    (45, []), (90, ["-noautorotate"]), (90, ["-autorotate=0"]),
    (0, ["-display_rotation", "90"]), (0, ["-display_rotation:v:0", "90"]),
])
def test_unmeasured_display_transform_cannot_use_probe_floor(rotation, extra):
    with pytest.raises(RuntimeError, match="unverified display transform"):
        av1_probe_memory_floor([CMD[0], *extra, *CMD[1:]], _rotated_profile(rotation))


def test_default_180_rotation_and_unrotated_noautorotate_keep_floor():
    assert av1_probe_memory_floor(CMD, _rotated_profile(180)) == 512 * 1024**2
    assert av1_probe_memory_floor([CMD[0], "-noautorotate", *CMD[1:]],
                                  _rotated_profile(0)) == 512 * 1024**2



@pytest.mark.parametrize(("fmt", "raw_depth", "expected"), [
    (None, None, 768), ("yuv420p9le", None, 768),
    ("yuv422p", None, 768), ("yuv444p", None, 768),
    ("yuv420p", "8", 640), ("nv12", "8", 640),
    ("yuv420p10le", "10", 768),
])
def test_uhd_probe_requires_known_8bit_420_for_lower_floor(fmt, raw_depth, expected):
    raw = {"index": 0, "codec_type": "video", "codec_name": "hevc", "width": 3840,
           "height": 2160, "duration": "60", "avg_frame_rate": "30/1"}
    if fmt is not None:
        raw["pix_fmt"] = fmt
    if raw_depth is not None:
        raw["bits_per_raw_sample"] = raw_depth
    profile = parse_ffprobe_payload({"format": {"duration": "60"}, "streams": [raw]}, "neutral.mkv")
    assert av1_probe_memory_floor(CMD, profile) == expected * 1024**2


def test_unknown_hd_probe_floor_not_changed_by_uhd_precision_guard():
    profile = dict(PROFILE, bit_depth=0, pix_fmt=None)
    assert av1_probe_memory_floor(CMD, profile) == 512 * 1024**2


@pytest.mark.parametrize("extra", [
    {"side_data_list": [{"rotation": 90.6}]},
    {"tags": {"rotate": ".6"}},
    {"tags": {"rotate": "inf"}},
    {"side_data_list": [{"rotation": "-inf"}]},
    {"tags": {"rotate": "90"}, "side_data_list": [{"rotation": 180}]},
    {"tags": {"rotate": "invalid"}},
    {"side_data_list": [{"rotation": "nan"}]},
])
def test_real_parser_retains_raw_rotation_uncertainty_for_optional_floor(extra):
    raw = dict(RAW, index=0, codec_type="video", field_order="progressive",
               sample_aspect_ratio="1:1", duration="60", avg_frame_rate="30/1",
               r_frame_rate="30/1", **extra)
    # The normalized profile remains usable, even with nonfinite angle
    # tags, but its rounded/defaulted angle is not verified geometry.
    parsed = parse_ffprobe_payload({"format": {"duration": "60"}, "streams": [raw]}, "neutral.mkv")
    assert parsed["has_video"] and parsed["video_streams"][0] == raw
    with pytest.raises(RuntimeError, match="unverified display transform"):
        av1_probe_memory_floor(CMD, parsed)


@pytest.mark.parametrize("tag,angle", [("270", -90), ("0", 90), ("180", 180)])
def test_equivalent_declarations_or_zero_tag_fallback_keep_known_floor(tag, angle):
    raw = dict(RAW, index=0, codec_type="video", duration="60",
               tags={"rotate": tag}, side_data_list=[{"rotation": angle}])
    parsed = parse_ffprobe_payload({"format": {"duration": "60"}, "streams": [raw]}, "neutral.mkv")
    assert av1_probe_memory_floor(CMD, parsed) == 512 * 1024**2
