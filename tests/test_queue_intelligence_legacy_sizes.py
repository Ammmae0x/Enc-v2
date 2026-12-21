"""Queue scheduling tolerates legacy measurements without losing fairness."""

from types import SimpleNamespace

import pytest

from bot.utils import queue_intel


@pytest.mark.parametrize("unknown_size", ["n/a", "nan", 0, -1])
def test_quick_wins_accepts_numeric_strings_and_treats_bad_sizes_as_unknown(unknown_size):
    item_list = [(1, ["Unknown.mkv"]), (2, ["Large.mkv"]), (3, ["Small.mkv"])]
    state = SimpleNamespace(
        quick_wins_first=True,
        quick_streak=0,
        queue_meta={
            1: {"size_bytes": unknown_size},
            2: {"size_bytes": str(500 * 1024**2)},
            3: {"size_bytes": str(10 * 1024**2)},
        },
    )
    assert queue_intel.choose(item_list, state, claim=True)[0] == 3
    assert state.quick_streak == 1


@pytest.mark.parametrize(("streak_value", "selected"), [("n/a", 2), ("3.0", 1)])
def test_quick_wins_reads_restore_streak_without_stalling_queue(streak_value, selected):
    item_list = [(1, ["Large.mkv"]), (2, ["Small.mkv"])]
    state = SimpleNamespace(
        quick_wins_first=True,
        quick_streak=0,
        queue_meta={
            1: {"size_bytes": 500 * 1024**2, "quick_streak": streak_value},
            2: {"size_bytes": 10 * 1024**2},
        },
    )
    assert queue_intel.choose(item_list, state, claim=True)[0] == selected
