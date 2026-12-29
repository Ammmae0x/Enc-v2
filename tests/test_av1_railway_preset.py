"""Opt-in AV1 profiles cap height, preserve track maps, and never alter existing presets."""
import json
import shlex
import shutil
import subprocess

import pytest

from bot.utils.preset_utils import BUILTIN_PRESETS, validate_preset_command
from bot.workers.encoders.encode_cmd import apply_cgroup_tune


@pytest.mark.parametrize(("name", "crf", "preset"), [
    ("av1_railway720", "40", "8"), ("av1_railway720_hq", "38", "8"),
    ("av1_railway720_fast", "38", "9"),
])
def test_railway_av1_profiles_validate_and_preserve_tracks(name, crf, preset):
    template = BUILTIN_PRESETS[name]["command"]
    assert validate_preset_command(template)
    cmd = shlex.split(template.format("in.mkv", "out.mkv"))
    assert cmd[cmd.index("-c:v") + 1] == "libsvtav1"
    assert cmd[cmd.index("-preset") + 1] == preset
    assert cmd[cmd.index("-crf") + 1] == crf
    assert cmd[cmd.index("-pix_fmt") + 1] == "yuv420p10le"
    assert cmd[cmd.index("-c:a") + 1] == "copy"
    assert cmd[cmd.index("-c:s") + 1] == "copy"
    assert cmd[cmd.index("-svtav1-params") + 1] == "lp=2:lookahead=10"
    assert cmd[cmd.index("-threads:v") + 1] == "2"
    assert cmd[cmd.index("-filter_threads") + 1] == "2"
    assert cmd[cmd.index("-vf") + 1] == (
        "scale=-2:'trunc(min(720,ih)/2)*2':flags=lanczos,hqdn3d=1.2:1.2:4:4"
    )
    mem = {"source": "cgroup_v2", "explicit_limit": True, "effective_limit_bytes": 1024**3,
           "available_bytes": 750 * 1024**2, "pct": 30,
           "stat": {"anon": 100 * 1024**2, "file": 20 * 1024**2},
           "psi": {"some": {"avg10": 0}, "full": {"avg10": 0}}}
    tuned, _ = apply_cgroup_tune(cmd, src_width=1920, src_height=1080,
                                 src_codec="h264", src_fps=30, pix_fmt="yuv420p", bit_depth=8,
                                 cgroup_vcpus=2, memory=mem)
    assert "lp=2:lookahead=10" in tuned
    conservative, _ = apply_cgroup_tune(cmd, src_width=3840, src_height=2160,
                                        pix_fmt="yuv420p", bit_depth=8,
                                        cgroup_vcpus=2, memory=mem)
    assert "lp=1:lookahead=8" in conservative
    assert conservative[conservative.index("-filter_threads") + 1] == "1"


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"),
                    reason="FFmpeg required")
@pytest.mark.parametrize("name", ["av1_railway720", "av1_railway720_fast", "av1_railway720_uhd8", "av1_railway720_hq_lowmem"])
def test_railway_av1_preset_encodes_odd_source_and_retains_audio(tmp_path, name):
    ffmpeg = shutil.which("ffmpeg")
    available = subprocess.run([ffmpeg, "-hide_banner", "-encoders"],
                               check=True, capture_output=True, text=True, timeout=10)
    if "libsvtav1" not in available.stdout:
        pytest.skip("SVT-AV1 unavailable on this host")
    source, out = tmp_path / "odd.mkv", tmp_path / "out.mkv"
    subprocess.run([ffmpeg, "-v", "error", "-f", "lavfi", "-i",
                    "testsrc=size=161x91:rate=10:duration=0.4",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=0.4",
                    "-c:v", "ffv1", "-pix_fmt", "bgr0", "-c:a", "pcm_s16le",
                    "-threads", "1", str(source)],
                   capture_output=True, check=True, timeout=20)
    cmd = shlex.split(BUILTIN_PRESETS[name]["command"].format(source, out))
    tuned, _ = apply_cgroup_tune(cmd, src_width=161, src_height=91,
                                 cgroup_mem_bytes=1024**3, cgroup_vcpus=2)
    subprocess.run(tuned, capture_output=True, check=True, timeout=25)
    result = subprocess.run(["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(out)],
                            capture_output=True, check=True, text=True, timeout=10)
    streams = json.loads(result.stdout)["streams"]
    video = next(s for s in streams if s["codec_type"] == "video")
    audio = next(s for s in streams if s["codec_type"] == "audio")
    assert video["codec_name"] == "av1" and video["pix_fmt"] == "yuv420p10le"
    assert (video["width"], video["height"]) == (160, 90)
    assert audio["codec_name"] == "pcm_s16le"



def test_uhd8_stock_profile_keeps_measured_decoder_and_lp():
    from bot.utils.av1_admission import measured_scaled_av1_floor

    command = BUILTIN_PRESETS["av1_railway720_uhd8"]["command"]
    assert validate_preset_command(command)
    cmd = shlex.split(command.format("in.mkv", "out.mkv"))
    assert cmd[cmd.index("-threads:v") + 1] == "1"
    assert cmd[cmd.index("-filter_threads") + 1] == "1"
    assert cmd[cmd.index("-threads") + 1] == "2"
    assert cmd[cmd.index("-preset") + 1] == "9"
    assert cmd[cmd.index("-crf") + 1] == "38"
    assert cmd[cmd.index("-svtav1-params") + 1] == "lp=1:lookahead=8"
    assert cmd[cmd.index("-c:a") + 1] == "copy" and cmd[cmd.index("-c:s") + 1] == "copy"
    profile = {"width": 3840, "height": 2160, "vcodec": "hevc",
               "pix_fmt": "yuv420p", "bit_depth": 8, "fps": 30}
    assert measured_scaled_av1_floor(cmd, profile) == 640 * 1024**2


def test_hq_lowmem_stock_profile_retains_quality_and_memory_floor():
    from bot.utils.av1_admission import measured_scaled_av1_floor

    stock = BUILTIN_PRESETS["av1_railway720_hq"]["command"]
    candidate = BUILTIN_PRESETS["av1_railway720_hq_lowmem"]["command"]
    assert candidate == stock.replace("lp=2:lookahead=10", "lp=2:lookahead=10:hierarchical-levels=4")
    assert validate_preset_command(candidate)
    cmd = shlex.split(candidate.format("in.mkv", "out.mkv"))
    profile = {"width": 1920, "height": 1080, "vcodec": "h264",
               "pix_fmt": "yuv420p", "bit_depth": 8, "fps": 30}
    assert measured_scaled_av1_floor(cmd, profile) == 704 * 1024**2
    mem = {"source": "cgroup_v2", "explicit_limit": True, "effective_limit_bytes": 1024**3,
           "available_bytes": 750 * 1024**2, "pct": 30,
           "stat": {"anon": 100 * 1024**2, "file": 20 * 1024**2},
           "psi": {"some": {"avg10": 0}, "full": {"avg10": 0}}}
    tuned, _ = apply_cgroup_tune(cmd, src_width=1920, src_height=1080,
                                 src_codec="h264", src_fps=30, pix_fmt="yuv420p", bit_depth=8,
                                 cgroup_vcpus=2, memory=mem)
    assert "lp=2:lookahead=10:hierarchical-levels=4" in tuned
