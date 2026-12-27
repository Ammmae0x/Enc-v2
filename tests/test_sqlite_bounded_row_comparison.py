"""Queue-like SQLite stores compare old values in bounded batches."""

from contextlib import closing

import pytest

from bot.utils.sqlite_state import State, WriteReceipt


@pytest.mark.parametrize("count", [65, 130, 300])
def test_bounded_old_row_reads_and_receipt_rollback(tmp_path, count):
    initial = {(1, i): {"label": str(i) + "a" * 1024, "nested": {"values": [i, i + 1]}}
               for i in range(count)}
    with closing(State(tmp_path / "state.db", {"queue_meta": tmp_path / "meta.pkl"})) as state:
        state.write(queue_meta=initial)
        sql = []
        state.db.set_trace_callback(sql.append)
        changed = dict(initial)
        # Change, remove, append and reorder across batch boundaries.
        changed[(1, count - 1)] = {"label": "changed"}
        del changed[(1, 2)]
        changed[(1, count + 1)] = {"label": "new"}
        moved = changed.pop((1, 0))
        changed[(1, 0)] = moved
        receipt = WriteReceipt()
        receipt.run(lambda: state.write(queue_meta=changed))
        reads = [line for line in sql if line.startswith("SELECT key,pos,value FROM records WHERE")]
        assert reads and all(" key IN (" in line for line in reads), "avoid whole-store value materialization"
        assert len(reads) >= 2
        assert list(state.read("queue_meta").items()) == list(changed.items())
        assert len(receipt.changes) == sum(1 for pos, (key, value) in enumerate(changed.items())
                                           if key not in initial or list(initial).index(key) != pos
                                           or initial[key] != value) + 1
        receipt.rollback()
        assert list(state.read("queue_meta").items()) == list(initial.items())
        state.db.set_trace_callback(None)
        changes = state.db.total_changes
        state.write(queue_meta=initial)
        assert state.db.total_changes == changes
        state.write(queue_meta={})
        assert state.read("queue_meta") == {}


def test_bounded_comparison_rollback_on_invalid_late_value(tmp_path):
    initial = {(1, i): {"value": i} for i in range(130)}
    with closing(State(tmp_path / "state.db", {"queue_meta": tmp_path / "meta.pkl"})) as state:
        state.write(queue_meta=initial)
        changed = dict(initial)
        changed[(1, 0)] = {"value": "changed"}
        changed[(1, 129)] = {"value": object()}
        with pytest.raises(TypeError):
            state.write(queue_meta=changed)
        assert state.read("queue_meta") == initial
