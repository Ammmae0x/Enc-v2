import pickle
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from types import SimpleNamespace

import pytest

from bot.utils.bot_utils import Qbit_c
from bot.utils.sqlite_state import State
from scripts.export_local_state import export


def test_migration_incremental_restart(tmp_path):
    db = tmp_path / "state"
    paths = {
        k: tmp_path / f"{k}.pkl" for k in ("queue", "batches", "queue_meta", "thumb")
    }
    queue = {
        (-100, i): [
            f"Show {i}.mkv",
            (1, None),
            (None, None, ("tg", ""), None, (False, None)),
        ]
        for i in range(925)
    }
    meta = {k: {"data": {1: {b"hello", b"world"}}} for k in queue}
    for store, value in {
        "queue": queue,
        "batches": {(1, 2): [Qbit_c(1, ["a"]), {1: True}]},
        "queue_meta": meta,
        "thumb": None,
    }.items():
        paths[store].write_bytes(pickle.dumps(value))
    original = paths["queue"].read_bytes()
    with closing(State(db, paths)) as s:
        for key, val in {
            "journal_mode": "wal",
            "busy_timeout": 5000,
            "foreign_keys": 1,
            "synchronous": 1,
            "user_version": 1,
        }.items():
            assert s.db.execute("PRAGMA " + key).fetchone() == (val,)
        assert list(s.read("queue").items()) == list(queue.items())
        assert s.read("batches")[(1, 2)][0].file_list == ["a"]
        assert s.read("queue_meta") == meta
        changes = s.db.total_changes
        queue[(-100, 100)][0] = "updated"
        s.write(queue=queue, queue_meta=meta)
        assert s.db.total_changes == changes + 1
        with pytest.raises(TypeError):
            s.write(queue={}, queue_meta={(1, 2): object()})
        assert s.read("queue") == queue
        s.write(queue=dict(reversed(queue.items())))
        assert list(s.read("queue")) == list(reversed(queue))
    with pytest.raises(sqlite3.ProgrammingError):
        s.read("queue")
    export(db, tmp_path / "export")
    assert (
        pickle.loads((tmp_path / "export" / ".local_queue.pkl").read_bytes()) == queue
    )
    with closing(State(db, paths)) as s:
        s.write(queue={}, queue_meta={})
    with closing(State(db, paths)) as s:
        assert not s.read("queue")
    assert not paths["queue"].exists()
    assert paths["queue"].with_name("queue.pkl.migrated").read_bytes() == original


def test_bad_snapshot_rolls_back(tmp_path):
    paths = {"queue": tmp_path / "queue.pkl", "history": tmp_path / "history.pkl"}
    paths["history"].write_bytes(b"corrupt")
    db = tmp_path / "state"
    with pytest.raises(ValueError, match="history.pkl"):
        State(db, paths)
    paths["history"].write_bytes(pickle.dumps({}))
    (tmp_path / "queue.pickle").write_bytes(pickle.dumps({"1 2": ["item", (0, None)]}))
    with closing(State(db, paths)) as state:
        assert (1, 2) in state.read("queue")


def test_serialized_writes_and_disk_full(tmp_path):
    with closing(State(tmp_path / "db", {"users": tmp_path / "users.pkl"})) as state:
        with ThreadPoolExecutor(4) as pool:
            list(pool.map(lambda i: state.write(users=str(i)), range(50)))
        previous = state.read("users")
        pages = state.db.execute("pragma page_count").fetchone()[0]
        state.db.execute(f"pragma max_page_count={pages}")
        with pytest.raises(sqlite3.OperationalError, match="full"):
            state.write(users="x" * 100000)
        assert state.read("users") == previous


def test_facade_registry_and_dependencies(monkeypatch):
    from bot.workers.auto import transcode, transcode_retry
    from bot.workers.handlers import queue, queue_enqueue

    assert queue.pencode is queue_enqueue.pencode
    assert transcode.defer_retry is transcode_retry.defer_retry
    monkeypatch.setattr(queue, "_PRIORITY_MAP", {"special": 8})
    assert queue_enqueue._resolve_priority_flag(SimpleNamespace(pri="special"))[0] == 8
    monkeypatch.setattr(transcode, "_job_attempts", {(1, 2): 3})
    assert transcode_retry.retry_attempts((1, 2)) == 3
