"""Only a known short output can skip its existing optional RAM wait."""
import pytest

from bot.utils import sample_utils


@pytest.mark.parametrize("profile,expected", [
    ({"duration": 30.0}, True),
    ({"duration": 90.0}, False),
    ({"duration": 120.0}, False),
    ({"duration": 120.0, "video_streams": [{"duration": "30"}]}, True),
    (None, False),
    ({}, False),
    ({"duration": 0}, False),
    ({"duration": "unknown"}, False),
    ({"duration": float("inf")}, False),
])
def test_known_short_auto_sample_preflight(monkeypatch, profile, expected):
    monkeypatch.setattr(sample_utils, "get_effective_auto_sample_min_duration", lambda: 90)
    assert sample_utils.skip_known_short_auto_sample(profile, None) is expected


def test_invalid_sample_options_keep_existing_validation_path(monkeypatch):
    monkeypatch.setattr(sample_utils, "get_effective_auto_sample_min_duration", lambda: 90)
    assert not sample_utils.skip_known_short_auto_sample({"duration": 30.0}, "-res invalid")
