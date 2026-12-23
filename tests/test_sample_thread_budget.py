"""The sample worker must apply its explicit budget to decode and filters too."""
import pytest

from bot.utils.sample_utils import SampleOptions, build_sample_segment_args


@pytest.mark.parametrize("threads", [1, 4])
def test_sample_thread_budget_bounds_input_filter_and_output(threads):
    argv = build_sample_segment_args(
        "source.mp4", 1, 2, "sample.mp4", SampleOptions(stamp=False),
        has_audio=False, threads=threads,
    )
    input_index = argv.index("-i")
    assert argv[:input_index].count("-threads") == 1
    assert argv[argv.index("-threads") + 1] == str(threads)
    assert argv[argv.index("-filter_threads") + 1] == str(threads)
    assert argv[input_index + 2:].count("-threads") == 1


def test_fast_streamcopy_does_not_add_decoder_or_filter_threads():
    argv = build_sample_segment_args(
        "source.mp4", 1, 2, "sample.mkv", SampleOptions(fast=True),
        has_audio=False, threads=1,
    )
    assert "-threads" not in argv[:argv.index("-i")]
    assert "-filter_threads" not in argv
    assert argv[argv.index("-c") + 1] == "copy"
