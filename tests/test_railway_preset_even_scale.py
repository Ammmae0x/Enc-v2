"""The low-RAM 720p preset should avoid odd 4:2:0 dimensions and cover art."""
import json
import shlex
import shutil
import subprocess

import pytest

from bot.utils.preset_utils import BUILTIN_PRESETS
from bot.workers.encoders.encode import apply_cgroup_tune, maybe_prepare_smart_remux


def _run(args):
    return subprocess.run(args, capture_output=True, text=True, timeout=25, check=True)


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="FFmpeg required")
def test_railway_builtin_handles_odd_height(tmp_path):
    src, out = tmp_path / "odd.mkv", tmp_path / "out.mkv"
    _run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=641x719:rate=10:duration=0.3",
          "-c:v", "ffv1", "-pix_fmt", "bgr0", "-threads", "1", str(src)])
    cmd = shlex.split(BUILTIN_PRESETS["hevc720_railway"]["command"].format(src, out))
    assert cmd[cmd.index("-map") + 1] == "0:V:0"
    tuned, _ = apply_cgroup_tune(cmd, src_width=641, src_height=719,
                               cgroup_mem_bytes=1024**3, cgroup_vcpus=2)
    _run(tuned)
    result = json.loads(_run(["ffprobe", "-v", "error", "-select_streams", "v:0",
                             "-show_entries", "stream=width,height,pix_fmt", "-of", "json", str(out)]).stdout)
    assert result["streams"] == [{"width": 640, "height": 718, "pix_fmt": "yuv420p10le"}]


@pytest.mark.parametrize(("width", "height", "remux"), [(1280, 720, True), (640, 480, True),
                                                        (641, 480, False), (640, 479, False),
                                                        (1920, 1080, False)])
def test_even_cap_keeps_smart_remux_only_when_scale_is_noop(width, height, remux):
    cmd = ["ffmpeg", "-i", "in.mkv", "-vf", "scale=-2:'trunc(min(720,ih)/2)*2':flags=lanczos",
           "-map", "0:V:0", "-c:v", "libx265", "-pix_fmt", "yuv420p10le", "out.mkv"]
    meta = {"vcodec": "hevc", "width": width, "height": height, "vbitrate_bps": 200_000,
            "pix_fmt": "yuv420p10le"}
    rewritten, ok, _ = maybe_prepare_smart_remux(cmd, meta, max_kbps=2500, max_height=1080)
    assert ok is remux
    if remux:
        assert "-vf" not in rewritten and rewritten[rewritten.index("-c:v") + 1] == "copy"
    else:
        assert rewritten == cmd


@pytest.mark.parametrize("vf", [
    "scale=-2:'trunc(min(720,iw)/2)*2'",
    "scale=-2:'trunc(min(720,ih)/2)*2':force_divisible_by=4",
    "scale=-2:'trunc(min(720,ih)/2)*2':force_original_aspect_ratio=decrease",
    "scale=-2:'trunc(min(720,ih)/2)*2',crop=640:480",
])
def test_complex_even_scale_variants_are_not_assumed_noop(vf):
    cmd = ["ffmpeg", "-i", "in.mkv", "-vf", vf, "-c:v", "libx265", "out.mkv"]
    meta = {"vcodec": "hevc", "width": 1280, "height": 720, "vbitrate_bps": 200_000}
    assert maybe_prepare_smart_remux(cmd, meta, max_kbps=2500, max_height=1080)[1] is False
