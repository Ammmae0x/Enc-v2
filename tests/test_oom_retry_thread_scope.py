"""OOM retry must bound decoder, encoder and both filter thread options."""

import shlex

import pytest

from bot.workers.encoders.encode import build_low_memory_command


@pytest.mark.parametrize("as_string", [False, True])
@pytest.mark.parametrize(("output_flag", "output_value", "expected"), [
    (None, None, None),
    ("-threads:v:0", "1", "1"),
    ("-threads:v:0", "9", "2"),
    ("-threads", "1", "1"),
])
def test_oom_retry_keeps_separate_encoder_thread_cap(as_string, output_flag, output_value, expected):
    argv = ["ffmpeg", "-threads", "1", "-i", "input clip.mkv", "-c:v", "libx265"]
    if output_flag:
        argv += [output_flag, output_value]
    argv += ["output clip.mkv"]
    original = shlex.join(argv) if as_string else argv
    capped, changed, _ = build_low_memory_command(original)
    assert changed
    tuned = shlex.split(capped) if as_string else capped
    end_input = tuned.index("-i") + 2
    assert tuned[tuned.index("-threads") + 1] == "1"
    output = tuned[end_input:]
    assert output.count("-threads") == 1
    if output_flag == "-threads:v:0":
        assert output.index("-threads") < output.index(output_flag)
        assert output[output.index(output_flag) + 1] == expected
    assert output[output.index("-threads") + 1] == ("1" if output_flag == "-threads" else "2")
    assert build_low_memory_command(capped)[1] is False


@pytest.mark.parametrize("flag", ["-filter_threads", "-filter_complex_threads"])
def test_oom_retry_caps_both_filter_thread_types(flag):
    argv = ["ffmpeg", "-i", "in.mkv", flag, "16", "-c:v", "libx264", "out.mkv"]
    capped, changed, _ = build_low_memory_command(argv)
    assert changed
    for option in ("-filter_threads", "-filter_complex_threads"):
        assert capped.count(option) == 1
        assert capped[capped.index(option) + 1] == "1"
    assert build_low_memory_command(capped)[1] is False


@pytest.mark.parametrize("flag", ["-threads", "-threads:v", "-threads:v:0"])
def test_oom_retry_caps_specific_decoder_threads_and_output(flag):
    argv = ["ffmpeg", flag, "12", "-i", "in.mkv", "-c:v", "libx264", "out.mkv"]
    capped, changed, _ = build_low_memory_command(argv)
    assert changed
    assert capped[capped.index(flag) + 1] == "2"
    output = capped[capped.index("-i") + 2:]
    assert output[output.index("-threads") + 1] == "2"
    assert build_low_memory_command(capped)[1] is False


@pytest.mark.parametrize("as_string", [False, True])
def test_oom_retry_adds_missing_video_decoder_cap_even_with_output_already_bounded(as_string):
    argv = ["ffmpeg", "-i", "input clip.mkv", "-c:v", "libx265", "-threads", "2",
            "-filter_threads", "1", "-filter_complex_threads", "1",
            "-x265-params", "pools=1:frame-threads=1:rc-lookahead=10", "output.mkv"]
    original = shlex.join(argv) if as_string else argv
    tuned, changed, _ = build_low_memory_command(original)
    assert changed
    tokens = shlex.split(tuned) if as_string else tuned
    before = tokens[:tokens.index("-i")]
    assert before == ["ffmpeg", "-threads:v", "2"]
    assert build_low_memory_command(tuned)[1] is False


def test_oom_retry_decoder_default_preserves_smaller_specific_input_value():
    argv = ["ffmpeg", "-threads:v:0", "1", "-i", "in.mkv", "-c:v", "libx264", "out.mkv"]
    tuned, changed, _ = build_low_memory_command(argv)
    assert changed
    before = tuned[:tuned.index("-i")]
    assert before == ["ffmpeg", "-threads:v", "2", "-threads:v:0", "1"]
    assert build_low_memory_command(tuned)[1] is False
