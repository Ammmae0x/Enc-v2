"""Series-grouped processing preserves the order of fractional episode numbers."""

from types import SimpleNamespace

import pytest

from bot.utils import queue_intel


@pytest.mark.parametrize(
    "names",
    [
        ["Show - 12.5.mkv", "Show - 12.25.mkv", "Show - 12.mkv"],
        ["Show EP ١٢٫٥.mkv", "Show EP ١٢٫٢٥.mkv", "Show EP ١٢.mkv"],
    ],
)
def test_series_grouping_runs_whole_then_fractional_episodes(names):
    state = SimpleNamespace(queue_meta={}, series_grouping_enabled=True)
    pending = [(i, [name]) for i, name in enumerate(names)]
    picked = []
    while pending:
        pick, _ = queue_intel.choose(pending, state)
        picked.append(pick)
        pending = [item for item in pending if item[0] != pick]
    assert picked == [2, 1, 0]
