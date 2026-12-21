"""History analytics rank compression results before rounding for display."""

from bot.utils import history_utils


def test_history_stats_rank_by_unrounded_savings(monkeypatch):
    records = [
        {"name": "best.mkv", "input_bytes": 10000, "output_bytes": 4996},
        {"name": "second_best.mkv", "input_bytes": 10000, "output_bytes": 4997},
        {"name": "worst.mkv", "input_bytes": 10000, "output_bytes": 5004},
        {"name": "second_worst.mkv", "input_bytes": 10000, "output_bytes": 5003},
    ]
    monkeypatch.setattr(history_utils, "ensure_history_dict", lambda: {"records": records})
    analytics = history_utils.compute_history_analytics()
    assert analytics["best"]["saved_pct"] == analytics["worst"]["saved_pct"] == 50.0
    assert analytics["best"]["name"] == "best.mkv"
    assert analytics["worst"]["name"] == "worst.mkv"
