"""Fast snapshot of ordinary immutable job options, with legacy deepcopy fallback."""

import copy

import pytest

from bot.config import _bot
from bot.utils import db_utils


@pytest.mark.parametrize("outer", [list, tuple])
@pytest.mark.parametrize("message_present", [False, True])
def test_snapshot_of_plain_immutable_queue_rows_needs_no_deepcopy(
    monkeypatch, outer, message_present,
):
    class Message:
        def __deepcopy__(self, _memo):
            raise AssertionError("runtime message must never be copied")

    options = ("", "balanced", ("tg", "None"), None, (False, None))
    entry = outer(("neutral.mkv", (1, Message() if message_present else None), options))
    monkeypatch.setattr(_bot, "queue", {(1, 2): entry})
    copies = []
    real_copy = copy.deepcopy

    def tracked(value, *args, **kwargs):
        copies.append(value)
        return real_copy(value, *args, **kwargs)

    monkeypatch.setattr(db_utils.copy, "deepcopy", tracked)
    result = db_utils._queue_snapshot()[(1, 2)]
    expected_type = list if message_present else outer
    assert type(result) is expected_type
    assert result == expected_type(("neutral.mkv", (1, None), options))
    if type(result) is list:
        assert result is not entry
        result[0] = "other.mkv"
        assert entry[0] == "neutral.mkv"
    assert not copies


def test_snapshot_falls_back_to_deepcopy_for_mutable_nested_options(monkeypatch):
    options = ("", "balanced", ("tg", "None"), {"nested": [1, 2]}, (False, None))
    row = ["neutral.mkv", (1, None), options]
    monkeypatch.setattr(_bot, "queue", {(1, 2): row})
    result = db_utils._queue_snapshot()[(1, 2)]
    assert result == row
    assert result is not row
    result[2][3]["nested"].append(3)
    assert row[2][3]["nested"] == [1, 2]


def test_snapshot_falls_back_for_subclasses_and_deep_legacy_tuples(monkeypatch):
    class MutableString(str):
        pass

    name = MutableString("neutral.mkv")
    name.extra = ["original"]
    deep = "option"
    for _ in range(12):
        deep = (deep,)
    rows = {(1, 2): [name, (1, None), deep], (1, 3): [deep, (1, None), None]}
    monkeypatch.setattr(_bot, "queue", rows)
    result = db_utils._queue_snapshot()
    assert result == rows
    assert result[(1, 2)][0] is not name
    result[(1, 2)][0].extra.append("changed")
    assert name.extra == ["original"]


@pytest.mark.parametrize("position", [0, 1, 2, 3, 4])
def test_snapshot_does_not_share_mutable_values_inside_standard_options(monkeypatch, position):
    class MutableString(str):
        pass

    value = MutableString("custom")
    value.extra = ["original"]
    options = ["", "balanced", ("tg", "None"), None, (False, None)]
    if position in (2, 4):
        options[position] = (options[position][0], value)
    else:
        options[position] = value
    row = ["neutral.mkv", (1, None), tuple(options)]
    monkeypatch.setattr(_bot, "queue", {(1, 2): row})
    result = db_utils._queue_snapshot()[(1, 2)]
    assert result == row
    copied = result[2][position]
    if position in (2, 4):
        copied = copied[1]
    assert copied is not value
    copied.extra.append("changed")
    assert value.extra == ["original"]


def test_queue_snapshot_pickle_matches_previous_projection(monkeypatch):
    import pickle

    shared_options = ("", "balanced", ("tg", "None"), None, (False, None))
    rows = {
        (1, 2): ["plain.mkv", (1, None), shared_options],
        (1, 3): ("tuple.mkv", (1, None), shared_options),
        (1, 4): ["legacy.mkv", [1, None], ["", "", ["tg", "None"], {"extra": [1]}, [False, None]]],
        (1, 5): ["message.mkv", (1, object()), shared_options],
    }
    monkeypatch.setattr(_bot, "queue", rows)
    expected = {}
    for qid, entry in rows.items():
        if entry[1][1] is not None:
            entry = [entry[0], (entry[1][0], None), entry[2]]
        expected[qid] = copy.deepcopy(entry)
    assert pickle.dumps(db_utils._queue_snapshot()) == pickle.dumps(expected)
