"""x264 private parameters cannot override configured low-memory thread limits."""

import shutil
import subprocess

import pytest

from bot.workers.encoders.encode import apply_cgroup_tune, build_low_memory_command


@pytest.mark.parametrize("flag", ["-x264-params", "-x264opts"])
@pytest.mark.parametrize("key", ["lookahead-threads", "lookahead_threads"])
@pytest.mark.parametrize(("threads", "lookahead", "expected_threads", "expected_la"), [
    ("8", "8", "2", "1"), ("0", "0", "2", "1"), ("1", "1", "1", "1"),
])
def test_x264_private_thread_caps(flag, key, threads, lookahead, expected_threads, expected_la):
    argv = ["ffmpeg", "-i", "in.mkv", "-c:v", "libx264", "-threads", "2", flag,
            f"threads={threads}:{key}={lookahead}:aq-mode=2", "out.mp4"]
    proactive, _ = apply_cgroup_tune(argv, cgroup_mem_bytes=1024**3, cgroup_vcpus=8)
    retry, _, _ = build_low_memory_command(argv)
    for command in (proactive, retry):
        params = dict(part.split("=", 1) for part in command[command.index(flag) + 1].split(":"))
        assert params["threads"] == expected_threads
        assert params[key] == expected_la
        assert params["aq-mode"] == "2"
    assert build_low_memory_command(retry)[1] is False


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg required")
def test_x264_oom_retry_effective_private_threads(tmp_path):
    output = tmp_path / "bounded.mp4"
    command = ["ffmpeg", "-hide_banner", "-loglevel", "info", "-f", "lavfi", "-i",
               "testsrc2=size=640x360:rate=12:duration=1", "-c:v", "libx264", "-threads", "2",
               "-x264-params", "threads=8:lookahead_threads=8", str(output)]
    tuned, _, _ = build_low_memory_command(command)
    result = subprocess.run(tuned, capture_output=True, text=True, check=True, timeout=20)
    assert " threads=2 " in result.stderr
    assert " lookahead_threads=1 " in result.stderr
    assert output.stat().st_size > 0
