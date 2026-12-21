"""Media tool inputs reject timestamps that cannot be used to seek."""

import pytest

from bot.utils.sample_utils import parse_time_to_seconds


@pytest.mark.parametrize("value", ["nan", "inf", "00:nan", "1:inf", "1:00:nan", "1e308:00"])
def test_timestamp_must_be_finite(value):
    with pytest.raises(ValueError, match="Invalid timestamp"):
        parse_time_to_seconds(value)


@pytest.mark.parametrize(("value", "seconds"), [("60.5", 60.5), ("2:03.75", 123.75), ("1:00:01", 3601)])
def test_finite_timestamp_parsing_is_unchanged(value, seconds):
    assert parse_time_to_seconds(value) == seconds
