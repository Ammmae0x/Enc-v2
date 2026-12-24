"""Ultra-low-memory CPU tuning must also bound the source video decoder."""

import shlex

import pytest

from bot.workers.encoders.encode import apply_cgroup_tune


@pytest.mark.parametrize("as_string", [False, True])
@pytest.mark.parametrize("cpus,expected", [(8, "2"), (0.5, "1")])
def test_ultra_low_ram_bounds_unconfigured_decoder_and_encoder(as_string, cpus, expected):
    argv = ["ffmpeg", "-i", "input clip.mkv", "-c:v", "libx265", "-crf", "28", "out.mkv"]
    cmd = shlex.join(argv) if as_string else argv
    tuned, _ = apply_cgroup_tune(cmd, cgroup_mem_bytes=1024**3, cgroup_vcpus=cpus)
    if as_string:
        tuned = shlex.split(tuned)
    before, after = tuned[:tuned.index("-i")], tuned[tuned.index("-i") + 2:]
    assert before[before.index("-threads:v") + 1] == expected
    assert after[after.index("-threads") + 1] == expected
    assert tuned[tuned.index("-crf") + 1] == "28"


@pytest.mark.parametrize("flag", ["-threads", "-threads:v", "-threads:v:0"])
def test_explicit_small_first_decoder_limit_is_preserved(flag):
    cmd = ["ffmpeg", flag, "1", "-i", "in.mkv", "-c:v", "libx264", "out.mp4"]
    tuned, _ = apply_cgroup_tune(cmd, cgroup_mem_bytes=1024**3, cgroup_vcpus=8)
    before = tuned[:tuned.index("-i")]
    if flag == "-threads:v:0":
        assert before == ["ffmpeg", "-threads:v", "2", flag, "1"]
    else:
        assert before == ["ffmpeg", flag, "1"]


def test_audio_only_thread_flag_does_not_leave_video_decoder_automatic():
    cmd = ["ffmpeg", "-threads:a:0", "1", "-i", "in.mkv", "-c:v", "libx264", "out.mp4"]
    tuned, _ = apply_cgroup_tune(cmd, cgroup_mem_bytes=1024**3, cgroup_vcpus=8)
    before = tuned[:tuned.index("-i")]
    assert before[before.index("-threads:v") + 1] == "2"
    assert before[before.index("-threads:a:0") + 1] == "1"
    assert before.index("-threads:v") < before.index("-threads:a:0")


def test_decoder_default_unchanged_with_ample_memory_and_remux():
    encode = ["ffmpeg", "-i", "in.mkv", "-c:v", "libx264", "out.mp4"]
    tuned, _ = apply_cgroup_tune(encode, cgroup_mem_bytes=8 * 1024**3, cgroup_vcpus=4)
    assert "-threads:v" not in tuned[:tuned.index("-i")]
    copy = ["ffmpeg", "-i", "in.mkv", "-c:v", "copy", "out.mkv"]
    assert apply_cgroup_tune(copy, cgroup_mem_bytes=1024**3, cgroup_vcpus=8) == (copy, None)


@pytest.mark.parametrize("mem_gib", [2, 4])
@pytest.mark.parametrize("cpus,expected", [(1.0, "1"), (2.0, "2")])
def test_small_cpu_memory_budget_bounds_auto_source_decoder(mem_gib, cpus, expected):
    argv = ["ffmpeg", "-i", "input.mkv", "-c:v", "libx265", "-crf", "28",
            "-x265-params", "pools=2:frame-threads=1:rc-lookahead=15",
            "-vf", "scale=-2:720:flags=lanczos", "out.mkv"]
    tuned, note = apply_cgroup_tune(argv, src_width=3840, src_height=2160,
                                   cgroup_mem_bytes=mem_gib * 1024**3, cgroup_vcpus=cpus)
    assert tuned[1:3] == ["-threads:v", expected]
    assert f"decoder_threads={expected}" in note
    for flag in ("-crf", "-vf"):
        assert tuned[tuned.index(flag) + 1] == argv[argv.index(flag) + 1]


def test_moderate_memory_larger_cpu_budget_keeps_existing_decoder_default():
    argv = ["ffmpeg", "-i", "input.mkv", "-c:v", "libx265", "out.mkv"]
    tuned, _ = apply_cgroup_tune(argv, src_width=3840, src_height=2160,
                                cgroup_mem_bytes=4 * 1024**3, cgroup_vcpus=4)
    assert "-threads:v" not in tuned[:tuned.index("-i")]


@pytest.mark.parametrize("flag", ["-threads", "-threads:v", "-threads:v:0"])
def test_moderate_memory_small_cpu_preserves_explicit_decoder_override(flag):
    argv = ["ffmpeg", flag, "1", "-i", "input.mkv", "-c:v", "libx264", "out.mp4"]
    tuned, _ = apply_cgroup_tune(argv, cgroup_mem_bytes=2 * 1024**3, cgroup_vcpus=2)
    before = tuned[:tuned.index("-i")]
    assert before == (["ffmpeg", "-threads:v", "2", flag, "1"] if flag == "-threads:v:0" else ["ffmpeg", flag, "1"])
