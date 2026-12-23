"""Invalid or unrepresentable ETA data must not break the dashboard clock."""
from datetime import UTC, datetime

import pytest

from bot.utils import time_utils


@pytest.mark.parametrize("value", [float("inf"), -float("inf"), float("nan"), "bad", 1e100])
def test_unrepresentable_continuous_finish_clock(value):
    now = datetime(2026, 12, 22, 10, tzinfo=UTC)
    assert time_utils.format_finish_clock(value, now=now, tz=UTC) == "N/A"
    assert time_utils.project_finish_clock_with_window(value, now=now, tz=UTC) == "N/A"


@pytest.mark.parametrize("value", [float("inf"), -float("inf"), float("nan"), "bad"])
def test_invalid_window_projection_is_unknown(value):
    now = datetime(2026, 12, 22, 10, tzinfo=UTC)
    window = {"start": "21:00", "end": "05:00"}
    assert time_utils.project_finish_datetime_with_window(value, now=now, window_cfg=window) is None
    assert time_utils.project_finish_clock_with_window(value, now=now, tz=UTC, window_cfg=window) == "N/A"


def test_datetime_boundary_returns_unknown_instead_of_overflow():
    now = datetime(9999, 12, 31, 23, 30, tzinfo=UTC)
    assert time_utils.format_finish_clock(3600, now=now, tz=UTC) == "N/A"
    assert time_utils.project_finish_datetime_with_window(3600, now=now) is None
    assert time_utils.project_finish_clock_with_window(
        3600, now=now, tz=UTC, window_cfg={"start": "21:00", "end": "05:00"},
    ) == "N/A"
