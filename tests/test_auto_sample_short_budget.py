"""A lowered auto-highlight threshold does not break its size budget."""

import pytest

from bot.utils import sample_utils


@pytest.mark.parametrize("duration", [2.04, 3.99])
def test_auto_sample_skips_when_no_one_second_clip_fits(duration):
    assert sample_utils.build_auto_sample_options(duration, min_duration=0) == (None, None)


@pytest.mark.parametrize("duration", [4.0, 4.027, 16.047, 25.019])
def test_auto_sample_segments_stay_under_one_quarter(duration):
    opts, plan = sample_utils.build_auto_sample_options(duration, min_duration=0)
    assert opts and plan
    segments = sample_utils.compute_sample_segments(duration, opts)
    assert segments
    assert sum(length for _, length in segments) <= duration / 4 + 1e-9
