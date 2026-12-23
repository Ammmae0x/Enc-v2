"""Invalid restored priority values must not stall queue selection."""
from types import SimpleNamespace

import pytest

from bot.utils.queue_intel import choose
from bot.workers.handlers.queue import _get_item_priority


@pytest.mark.parametrize("bad", [float("inf"), float("-inf"), float("nan"), True, False, "unknown", None, []])
def test_bad_restored_priority_is_normal_without_stalling_selection(bad):
    meta = {1: {"priority": bad}, 2: {"priority": "2"}, 3: {"priority": 0}}
    assert _get_item_priority(meta, 1) == 1
    assert _get_item_priority(meta, 2) == 2
    assert _get_item_priority(meta, 3) == 0
    state = SimpleNamespace(queue_meta=meta)
    assert choose([(1, ["a.mkv"]), (2, ["b.mkv"]), (3, ["c.mkv"])], state)[0] == 2
    assert choose([(1, ["a.mkv"]), (3, ["c.mkv"])], state)[0] == 1
