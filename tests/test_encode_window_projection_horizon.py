from datetime import UTC, datetime, timedelta

from bot.utils import time_utils


def test_long_queue_keeps_daily_pause_beyond_initial_projection_segments():
    start = datetime(2026, 1, 1, tzinfo=UTC)
    daily_hour = {"start": "00:00", "end": "01:00"}
    assert time_utils.project_finish_datetime_with_window(
        200 * 3600, now=start, window_cfg=daily_hour
    ) == start + timedelta(days=199, hours=1)


def test_queue_beyond_projection_limit_does_not_claim_a_finish_clock():
    start = datetime(2026, 1, 1, tzinfo=UTC)
    daily_hour = {"start": "00:00", "end": "01:00"}
    assert time_utils.project_finish_clock_with_window(
        1000 * 3600, now=start, window_cfg=daily_hour, tz=UTC
    ) == "N/A"
