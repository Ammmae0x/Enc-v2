"""Neutral history search regressions for incomplete attempts and invalid metric values."""
import pytest

from bot.utils import history_utils as history


def _search(monkeypatch, records, query):
    monkeypatch.setattr(history, "ensure_history_dict", lambda: {"records": records})
    return history.search_history(query)


def test_search_only_counts_completed_records_in_pagination(monkeypatch):
    records = [{"name": f"clip {i}", "saved_pct": 25} for i in range(11)]
    records.extend(
        {"name": f"clip attempt {i}", "status": status, "saved_pct": 50}
        for i, status in enumerate(("failed", "held", "pending", "cancelled", "quarantined"))
    )
    records.extend([{"name": "clip unsuccessful", "success": False},
                    {"name": "clip quarantined", "quarantined": True}])
    first = _search(monkeypatch, records, "clip")
    assert "attempt" not in first and "unsuccessful" not in first and "quarantined" not in first
    assert "Next · page:2" in first
    second = _search(monkeypatch, records, "clip page:2")
    assert second.startswith("clip 0 · ")
    assert "Next" not in second


@pytest.mark.parametrize("value", [True, False, float("nan"), float("inf"), -float("inf"), "unknown", None])
def test_non_measurements_do_not_match_numeric_filters(monkeypatch, value):
    record = {"name": "clip", "saved_pct": value, "ssim": value}
    for query in ("clip min_saved:-100", "clip max_ssim:1"):
        assert _search(monkeypatch, [record], query) == "No matching completed jobs."


def test_valid_legacy_numeric_text_and_bounds(monkeypatch):
    records = [
        {"name": "clip measured", "saved_pct": "42.5", "ssim": "0.9"},
        {"name": "clip impossible saving", "saved_pct": 101, "ssim": 0.9},
        {"name": "clip impossible similarity", "saved_pct": 50, "ssim": -1},
        {"name": "clip expanded", "saved_pct": -20, "ssim": 1},
    ]
    result = _search(monkeypatch, records, "clip min_saved:40 max_ssim:1")
    assert "clip measured" in result
    assert "impossible" not in result
    assert "clip expanded" not in result
    assert "clip expanded" in _search(monkeypatch, records, "clip min_saved:-30 max_ssim:1")


def test_unspecified_savings_display_as_unknown(monkeypatch):
    assert _search(monkeypatch, [{"name": "clip", "saved_pct": True}], "clip") == "clip · - · - · —"
    assert _search(monkeypatch, [{"name": "clip", "saved_pct": 0}], "clip") == "clip · - · - · 0%"
