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


def test_history_stats_sizes_normalized_once_per_row(monkeypatch):
    records = [
        {"name": "measured", "preset": "fast", "input_bytes": "100", "output_bytes": "75"},
        {"name": "legacy", "preset": "slow", "input_bytes": "invalid", "saved_pct": 10},
        {"name": "growth", "preset": "fast", "input_bytes": 20, "output_bytes": 40},
    ]
    monkeypatch.setattr(history_utils, "ensure_history_dict", lambda: {"records": records})
    original = history_utils._coerce_nonneg_int
    calls = []

    def counted(value):
        calls.append(value)
        return original(value)

    monkeypatch.setattr(history_utils, "_coerce_nonneg_int", counted)
    result = history_utils.compute_history_analytics()
    assert len(calls) == 2 * len(records)
    assert result["total_in"] == 120 and result["total_out"] == 115
    assert result["measured_size_jobs"] == 2
    assert result["measured_input_bytes"] == 120 and result["measured_output_bytes"] == 115
    assert result["best"]["name"] == "measured" and result["worst"]["name"] == "growth"
