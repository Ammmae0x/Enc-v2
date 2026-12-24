"""Cap frame rate ahead of a narrow, spatial-only downscale without changing frames."""
import shutil
import subprocess

import pytest

from bot.utils import intel_settings, video_intel
from bot.utils.media_profile import parse_ffprobe_payload, probe_media_profile


SCALE = "scale=-2:'min(720,ih)':flags=lanczos"


def _profile(**overrides):
    stream = {
        "index": 0, "codec_type": "video", "codec_name": "h264",
        "width": 1920, "height": 1080, "avg_frame_rate": "120/1",
        "pix_fmt": "yuv420p", "field_order": "progressive", "sample_aspect_ratio": "1:1",
    }
    stream.update(overrides)
    return parse_ffprobe_payload({"format": {"duration": "10"}, "streams": [stream]}, "test.mkv")


def _transform(profile, vf, info=None, codec="libx265", input_args=()):
    cmd = ["ffmpeg", *input_args, "-i", "test.mkv", "-c:v", codec, "-vf", vf, "out.mkv"]
    config = dict(intel_settings.DEFAULTS, smart_fps_cap=True, smart_fps_max=30)
    return video_intel.option(video_intel.transform(cmd, "out.mkv", profile, config, info or {}), "-vf")


@pytest.mark.parametrize("vf", [SCALE, "scale=-2:720", "scale=1280:720:flags=bicubic"])
def test_early_cap_only_for_known_spatial_downscale(vf):
    assert _transform(_profile(), vf) == "fps=30," + vf


@pytest.mark.parametrize("profile,vf,info", [
    (_profile(width=3840, height=2160), SCALE, {}),
    (_profile(pix_fmt="yuv420p10le"), SCALE, {}),
    (_profile(field_order="tt"), SCALE, {}),
    (_profile(sample_aspect_ratio="4:3"), SCALE, {}),
    (_profile(), SCALE, {"interlaced": True}),
    (_profile(), "scale=-2:720,drawtext=text='frame %{n}'", {}),
    (_profile(), "scale=-2:720:eval=frame", {}),
    (_profile(width=1280, height=720), SCALE, {}),
])
def test_unknown_temporal_or_memory_heavy_paths_keep_previous_order(profile, vf, info):
    prefix = "bwdif=mode=0:parity=-1:deint=1," if info.get("interlaced") else ""
    assert _transform(profile, vf, info) == prefix + vf + ",fps=30"


def test_hardware_paths_keep_previous_order():
    assert _transform(_profile(), SCALE, codec="hevc_nvenc") == SCALE + ",fps=30"
    assert _transform(_profile(), SCALE, input_args=("-hwaccel", "auto")) == SCALE + ",fps=30"


@pytest.mark.parametrize("vfr,codec", [(False, "libx264"), (True, "libx264"), (False, "libx265")])
async def test_codec_frames_and_timestamps_match_previous_scale_order(tmp_path, vfr, codec):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools unavailable")
    src = tmp_path / "source.mkv"
    args = ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=640x480:r=60:d=1",
            "-vf", "setsar=1" + (",select='not(eq(mod(n,5),0))'" if vfr else ""),
            "-c:v", "libx264", "-preset", "ultrafast", "-threads", "1", "-fps_mode", "vfr", str(src)]
    subprocess.run(args, check=True, timeout=30)
    profile = await probe_media_profile(str(src), raise_on_error=True)
    vf = "scale=-2:'min(240,ih)':flags=lanczos"
    actual = _transform(profile, vf)
    assert actual == "fps=30," + vf
    results = []
    for tag, expression in (("previous", vf + ",fps=30"), ("optimized", actual)):
        dest = tmp_path / f"{tag}.mkv"
        enc = ["-c:v", codec, "-preset", "fast", "-crf", "28", "-threads", "1"]
        if codec == "libx265":
            enc += ["-pix_fmt", "yuv420p10le", "-x265-params", "pools=none:frame-threads=1:log-level=error"]
        subprocess.run(["ffmpeg", "-v", "error", "-threads", "1", "-i", str(src),
                        "-filter_threads", "1", "-vf", expression, "-an", *enc, str(dest)],
                       check=True, timeout=30)
        frames = subprocess.check_output(["ffmpeg", "-v", "error", "-i", str(dest), "-f", "framemd5", "-"], timeout=30)
        results.append(frames)
    assert results[0] == results[1]
