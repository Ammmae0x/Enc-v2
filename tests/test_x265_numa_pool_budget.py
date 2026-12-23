"""x265's valid NUMA pool syntax and alias must not bypass a cgroup budget."""
import shutil
import subprocess

import pytest

from bot.workers.encoders.encode import apply_cgroup_tune, build_low_memory_command


def make_cmd(params):
    return ["ffmpeg", "-i", "in.mkv", "-c:v", "libx265", "-x265-params", params, "out.mkv"]


@pytest.mark.parametrize("key", ["pools", "numa-pools"])
@pytest.mark.parametrize("value,expected", [
    ("*", "2"), ("+", "2"), ("-,+", "2"), ("", "2"), ("4,4", "2"),
    ("2,0", "2,0"), ("1,1", "1,1"), ("none", "none"), ("-", "-"),
])
def test_proactive_pool_budget_handles_numa_lists_and_alias(key, value, expected):
    cmd = make_cmd(f"{key}={value}:aq-mode=2")
    tuned, _ = apply_cgroup_tune(cmd, cgroup_mem_bytes=8 * 1024**3, cgroup_vcpus=2.0)
    params = dict(part.split("=", 1) for part in tuned[tuned.index("-x265-params")+1].split(":"))
    assert params[key] == expected
    assert params["aq-mode"] == "2"
    if key == "numa-pools":
        assert "pools" not in params, "avoid overriding the user's explicit alias with a default"


def test_oom_fallback_removes_overriding_numa_alias():
    cmd = make_cmd("pools=1:frame-threads=1:rc-lookahead=10:numa-pools=*:aq-mode=2")
    tuned, changed, _ = build_low_memory_command(cmd)
    params = dict(part.split("=", 1) for part in tuned[tuned.index("-x265-params")+1].split(":"))
    assert changed
    assert params["pools"] == "1" and "numa-pools" not in params
    assert params["aq-mode"] == "2"
    assert build_low_memory_command(tuned)[1] is False


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg required")
def test_tuned_numa_alias_is_accepted_by_real_x265():
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "info", "-f", "lavfi", "-i",
           "testsrc2=size=640x360:rate=10:duration=0.5", "-c:v", "libx265", "-preset", "fast",
           "-x265-params", "numa-pools=*:frame-threads=1:rc-lookahead=10",
           "-threads", "1", "-an", "-f", "null", "-"]
    tuned, _ = apply_cgroup_tune(cmd, cgroup_mem_bytes=1024**3, cgroup_vcpus=1.0)
    assert "numa-pools=1" in tuned[tuned.index("-x265-params")+1]
    result = subprocess.run(tuned, capture_output=True, text=True, check=True, timeout=15)
    assert "Unknown option" not in result.stderr
