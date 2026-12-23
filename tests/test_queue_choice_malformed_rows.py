"""A partially restored queue metadata map must not prevent valid jobs running."""
from types import SimpleNamespace

import pytest

from bot.utils.queue_intel import choose


@pytest.mark.parametrize("malformed", ["legacy", [], True, None])
def test_quick_wins_skips_malformed_size_rows_without_overwriting_them(malformed):
    items = [(1, ["Unknown.mkv"]), (2, ["Large.mkv"]), (3, ["Small.mkv"])]
    meta = {1: malformed, 2: {"size_bytes": 500 * 1024**2}, 3: {"size_bytes": 10 * 1024**2}}
    state = SimpleNamespace(queue_meta=meta, quick_wins_first=True, quick_streak=0)
    assert choose(items, state, claim=True)[0] == 3
    assert state.quick_streak == 1
    assert meta[1] is malformed
    assert meta[2]["quick_streak"] == 1


@pytest.mark.parametrize("malformed", ["legacy", [], True, None])
def test_series_grouping_skips_unwritable_legacy_continuation_marker(malformed):
    items = [(1, ["Series Ep 1.mkv"]), (2, ["Series Ep 2.mkv"]), (3, ["Other.mkv"])]
    meta = {1: malformed, 2: malformed, 3: {}}
    state = SimpleNamespace(queue_meta=meta, series_grouping_enabled=True)
    assert choose(items, state, claim=True)[0] == 1
    assert meta[1] is malformed and meta[2] is malformed
    assert choose(items[1:], state, claim=True)[0] == 2
