"""Restored priority values should not break read-only queue matching."""

import pytest

from bot.utils.queue_query import match_queue_items


@pytest.mark.parametrize("priority", [float("inf"), float("-inf"), float("nan"), False, True, None, "N/A"])
def test_legacy_priority_matches_normal(priority):
    items = [("active", ["active.mkv"]), ("legacy", ["legacy.mkv"]),
             ("low", ["low.mkv"]), ("high", ["high.mkv"])]
    metadata = {"legacy": {"priority": priority}, "low": {"priority": "0"},
                "high": {"priority": "2"}}
    for level, expected in [("normal", "legacy"), ("low", "low"), ("high", "high")]:
        assert [key for _, key, _ in match_queue_items(items, metadata, f"pri:{level}")] == [expected]
