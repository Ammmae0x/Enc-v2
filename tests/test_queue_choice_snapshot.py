"""Queue selection should normalize each eligible priority and size at most once."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from bot.utils import queue_intel
from bot.workers.handlers import queue


class ObservedRow(dict):
    size_reads = 0

    def get(self, key, default=None):
        if key == "size_bytes":
            self.size_reads += 1
        return super().get(key, default)


@pytest.mark.parametrize("quick", [False, True])
def test_queue_choice_single_pass_for_large_queue(monkeypatch, quick):
    items = [(i, [f"Episode {i}.mkv"]) for i in range(925)]
    meta = {
        i: ObservedRow(priority=0 if i < 5 else 1,
                       size_bytes=(500 if i % 2 else 10) * 1024**2)
        for i, _ in items
    }
    original = queue._get_item_priority
    counted = Mock(side_effect=original)
    monkeypatch.setattr(queue, "_get_item_priority", counted)
    state = SimpleNamespace(queue_meta=meta, quick_wins_first=quick,
                            quick_streak=0, day_night_size_split=False)
    selected, _ = queue_intel.choose(items, state, claim=True)
    # First eligible highest priority, or first small job in that lane.
    assert selected == (6 if quick else 5)
    assert counted.call_count == len(items)
    measured = sum(row.size_reads for row in meta.values())
    assert measured == (920 if quick else 0)
    assert all(row.size_reads <= 1 for row in meta.values())
