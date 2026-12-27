"""Recent History rendering reads only its own retained records and totals."""
from copy import deepcopy

import pytest

from bot.config import _bot
from bot.utils import history_utils


@pytest.mark.parametrize("limit", [1, 2, 10, 0, -1])
def test_recent_report_preserves_retained_order_and_leaves_history_untouched(monkeypatch, limit):
    raw = {
        "total_jobs": "4", "total_input_bytes": "4000", "total_output_bytes": 2000,
        "total_elapsed_s": "40",
        "records": [
            {"name": "evicted-neutral.mkv"}, None, {"name": "older-neutral.mkv"},
            {"name": "middle-neutral.mkv"}, "legacy", {"name": "newest-neutral.mkv"},
        ],
        "seen_unique_ids": {"old": {"size": 1000}, "malformed": None},
        "daily_history": {"invalid": {"jobs": 10}},
        "speed_ewma": {"old": "3.0"},
    }
    monkeypatch.setattr(history_utils, "MAX_HISTORY_RECORDS", 3)
    monkeypatch.setattr(_bot, "encode_history", raw)
    before = deepcopy(raw)
    expected_names = ["older-neutral.mkv", "middle-neutral.mkv", "newest-neutral.mkv"][-limit:]
    html = history_utils.format_history_report(limit)
    assert f"Recent Encodes (Last {min(limit, 3)})" in html
    assert "Completed Jobs:</b> <code>4</code>" in html
    assert "evicted-neutral.mkv" not in html
    for name in ["older-neutral.mkv", "middle-neutral.mkv", "newest-neutral.mkv"]:
        assert (name in html) == (name in expected_names)
    assert [html.index(name) for name in reversed(expected_names)] == sorted(
        html.index(name) for name in expected_names
    )
    assert _bot.encode_history is raw
    assert raw == before


def test_recent_report_never_normalizes_unrelated_mappings(monkeypatch):
    class Unused(dict):
        def items(self):
            raise AssertionError("recent history report traversed unrelated state")

    raw = {
        "records": [{"name": "neutral.mkv"}],
        "seen_unique_ids": Unused(),
        "speed_ewma": Unused(),
    }
    monkeypatch.setattr(_bot, "encode_history", raw)
    assert "neutral.mkv" in history_utils.format_history_report()


@pytest.mark.parametrize("raw", [None, [], {"records": ({"name": "legacy.mkv"},)}])
def test_recent_report_empty_legacy_matches_old_record_shape(monkeypatch, raw):
    monkeypatch.setattr(_bot, "encode_history", raw)
    assert "No completed encodes recorded yet." in history_utils.format_history_report()
    assert _bot.encode_history is raw
