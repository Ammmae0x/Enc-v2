"""Next-pending lookup need not rebuild the entire queue mapping."""

import pytest

from bot.utils import queue_utils
from bot.utils.bot_utils import encode_info


@pytest.mark.parametrize(
    "include_zero,stage_active,active,uploads,expected",
    [
        (True, False, 1, {2}, (3, 3)),
        (False, False, 1, {2}, (0, 0)),
        (False, True, 1, {2}, (3, 3)),
        (True, False, None, {1, 2, 3}, (None, None)),
        (False, False, 0, {1}, (2, 2)),
    ],
)
def test_first_pending_preserves_all_protected_slots(
    monkeypatch, include_zero, stage_active, active, uploads, expected
):
    monkeypatch.setattr(encode_info, "queue_id", active)
    monkeypatch.setattr(queue_utils, "_in_flight_upload_qids", lambda: frozenset(uploads))
    monkeypatch.setattr(queue_utils, "is_any_stage_active", lambda: stage_active)
    items = [(key, [f"clip-{key}"]) for key in range(4)]
    assert queue_utils.get_first_pending_slot(
        items, include_slot_zero=include_zero
    ) == expected
    assert queue_utils.get_first_pending_slot(
        [], include_slot_zero=include_zero
    ) == (None, None)


def test_first_pending_does_not_hash_unvisited_tail(monkeypatch):
    monkeypatch.setattr(encode_info, "queue_id", 1)
    monkeypatch.setattr(queue_utils, "_in_flight_upload_qids", lambda: frozenset({2}))

    class Key:
        hash_calls = 0

        def __hash__(self):
            self.hash_calls += 1
            return id(self)

    tail = [Key() for _ in range(1331)]
    items = [(key, None) for key in [0, 1, 2, 3, *tail]]
    assert queue_utils.get_first_pending_slot(items) == (3, 3)
    assert sum(key.hash_calls for key in tail) == 0
