"""The H.264 mobile preset should keep both dimensions even."""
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
def test_mobile_builtin_handles_odd_width(tmp_path):
    src, out = tmp_path / "odd.mkv", tmp_path / "out.mp4"
    _run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=641x719:rate=10:duration=0.3",
          "-c:v", "ffv1", "-pix_fmt", "bgr0", "-threads", "1", str(src)])
    cmd = shlex.split(BUILTIN_PRESETS["mobile_h264"]["command"].format(src, out))
    tuned, _ = apply_cgroup_tune(cmd, src_width=641, src_height=719,
                               cgroup_mem_bytes=1024**3, cgroup_vcpus=2)
    _run(tuned)
    result = json.loads(_run(["ffprobe", "-v", "error", "-select_streams", "v:0",
                             "-show_entries", "stream=width,height,pix_fmt", "-of", "json", str(out)]).stdout)
    assert result["streams"] == [{"width": 640, "height": 718, "pix_fmt": "yuv420p"}]


@pytest.mark.parametrize(("width", "height", "remux"), [
    (720, 1080, True), (1280, 720, True), (640, 480, True), (641, 480, False),
    (640, 479, False), (1920, 1080, False), (720, 1440, False),
])
def test_even_width_cap_keeps_smart_remux_only_when_noop(width, height, remux):
    cmd = ["ffmpeg", "-i", "in.mp4", "-vf", "scale='trunc(min(1280,iw)/2)*2':-2",
           "-c:v", "libx264", "-pix_fmt", "yuv420p", "out.mp4"]
    meta = {"vcodec": "h264", "width": width, "height": height, "vbitrate_bps": 200_000,
            "pix_fmt": "yuv420p"}
    rewritten, ok, _ = maybe_prepare_smart_remux(cmd, meta, max_kbps=2500, max_height=1080)
    assert ok is remux
    if remux:
        assert "-vf" not in rewritten and rewritten[rewritten.index("-c:v") + 1] == "copy"
    else:
        assert rewritten == cmd
