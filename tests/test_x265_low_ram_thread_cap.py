"""An explicit x265 frame-thread value cannot disable the low-RAM cap."""

import pytest

from bot.workers.encoders.encode import apply_cgroup_tune


@pytest.mark.parametrize(("memory_gib", "cpus", "height", "threads", "expected"), [
    (2, 8, 1080, "8", "2"),
    (2, 8, 1080, "0", "2"),
    (4, 1, 1080, "2", "1"),
    (2, 8, 1080, "1", "1"),
    (1, 8, 1080, "8", "1"),
    (16, 8, 1080, "4", "4"),
    (16, 8, 2160, "4", "4"),
])
def test_x265_explicit_frame_threads_respect_low_memory_policy(memory_gib, cpus, height, threads, expected):
    argv = ["ffmpeg", "-i", "in.mkv", "-c:v", "libx265", "-preset", "fast", "-crf", "28",
            "-x265-params", f"pools=1:frame-threads={threads}:aq-mode=2:rc-lookahead=15", "out.mkv"]
    tuned, _ = apply_cgroup_tune(argv, src_height=height, cgroup_mem_bytes=memory_gib * 1024**3,
                                 cgroup_vcpus=cpus)
    params = dict(part.split("=", 1) for part in tuned[tuned.index("-x265-params") + 1].split(":"))
    assert params["frame-threads"] == expected
    assert params["aq-mode"] == "2"
    assert params["rc-lookahead"] == ("12" if memory_gib <= 1 else "15")
    assert params["pools"] == "1"
    assert tuned[tuned.index("-crf") + 1] == "28"
    assert tuned[tuned.index("-preset") + 1] == "fast"
