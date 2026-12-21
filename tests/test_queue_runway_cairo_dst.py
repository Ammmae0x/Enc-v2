"""The queue runway uses real encode capacity during Cairo clock changes."""
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from bot.utils.history_utils import compute_queue_runway


@pytest.mark.parametrize(
    ("when", "start", "end", "expected"),
    [
        ((2026, 10, 29, 23, 20), "23:00", "23:30", 1),
        ((2026, 4, 23, 23, 30), "00:30", "00:50", 0),
    ],
)
def test_runway_counts_actual_cairo_encode_window(when, start, end, expected):
    result = compute_queue_runway(
        [{"size_bytes": 1024, "media_seconds": 1200, "preset": "fixture"}],
        throughput_stats={},
        history_entries=[{"media_seconds": 1200, "encode_seconds": 1200, "preset": "fixture"}],
        window_cfg={"start": start, "end": end},
        now=datetime(*when, tzinfo=ZoneInfo("Africa/Cairo")),
    )
    assert result["typical_12h"] == expected
