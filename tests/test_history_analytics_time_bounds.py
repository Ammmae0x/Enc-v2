"""History windows must exclude future-dated records."""
import pytest

from bot.config import _bot
from bot.utils import history_utils


@pytest.mark.parametrize(("window", "days"), [("7d", 7), ("30d", 30)])
def test_history_analytics_honors_both_bounds(window, days, monkeypatch):
    now = 1_800_000_000.0
    start = now - days * 86400
    monkeypatch.setattr(_bot, "encode_history", {
        "records": [
            {"name": "older", "timestamp": start - 0.01, "input_bytes": 100},
            {"name": "start", "timestamp": start, "input_bytes": 100, "output_bytes": 75},
            {"name": "now", "timestamp": now, "input_bytes": 100, "output_bytes": 50},
            {"name": "future", "timestamp": now + 0.01, "input_bytes": 10000},
        ],
    })
    stats = history_utils.compute_history_analytics(window, now_ts=now)
    assert [row["name"] for row in stats["records"]] == ["start", "now"]
    assert stats["total_in"] == 200 and stats["total_out"] == 125
    assert stats["best"]["name"] == "now"
    assert history_utils.compute_history_analytics("all", now_ts=now)["count"] == 4
