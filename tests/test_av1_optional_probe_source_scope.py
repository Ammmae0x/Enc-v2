"""Do not use underestimated measured floors for conflicting source metadata."""
import pytest

from bot.utils.av1_probe_admission import av1_probe_memory_floor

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
