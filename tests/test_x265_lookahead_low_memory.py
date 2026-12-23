"""Low-memory rewrites must not increase an explicitly smaller lookahead."""

import pytest

from bot.workers.encoders.encode import apply_cgroup_tune, build_low_memory_command


def _command(lookahead):
    return ["ffmpeg", "-i", "in.mkv", "-c:v", "libx265", "-preset", "fast", "-crf", "28",
            "-x265-params", f"pools=1:frame-threads=1:bframes=0:rc-lookahead={lookahead}:aq-mode=2", "out.mkv"]


def _params(argv):
    return dict(part.split("=", 1) for part in argv[argv.index("-x265-params") + 1].split(":"))


@pytest.mark.parametrize(("lookahead", "expected"), [("0", "0"), ("3", "3"), ("15", "12")])
def test_ultra_low_ram_cap_does_not_increase_x265_lookahead(lookahead, expected):
    tuned, _ = apply_cgroup_tune(_command(lookahead), cgroup_mem_bytes=1024**3, cgroup_vcpus=2)
    params = _params(tuned)
    assert params["rc-lookahead"] == expected
    assert params["bframes"] == "0" and params["aq-mode"] == "2"
    assert params["pools"] == params["frame-threads"] == "1"


@pytest.mark.parametrize(("lookahead", "expected"), [("0", "0"), ("3", "3"), ("10", "10"), ("15", "10"), ("bad", "10")])
def test_oom_fallback_does_not_increase_x265_lookahead(lookahead, expected):
    tuned, changed, _ = build_low_memory_command(_command(lookahead))
    assert changed
    params = _params(tuned)
    assert params["rc-lookahead"] == expected
    assert params["bframes"] == "0" and params["aq-mode"] == "2"
    assert params["pools"] == params["frame-threads"] == "1"
    assert build_low_memory_command(tuned)[1] is False
