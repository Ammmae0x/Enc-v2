"""Local SQLite report stores are registered without introducing credential stores."""
from bot.utils.sqlite_state import State


def test_ordinary_media_report_collections_survive_sqlite_reopen(tmp_path):
    path = tmp_path / "state.sqlite3"
    values = {"workflows": [{"id": "synthetic"}], "history_manual_tags": {"id": ["#keep"]},
              "job_timelines": [{"job_id": "j1"}], "adaptive_calibration": {"bucket": {"count": 1}}}
    state = State(str(path), {})
    try:
        state.write(**values)
        assert all(state.read(name) == value for name, value in values.items())
        version = state.db.execute("PRAGMA user_version").fetchone()[0]
        assert version == 1
    finally:
        state.close()
    reopen = State(str(path), {})
    try:
        assert all(reopen.read(name) == value for name, value in values.items())
    finally:
        reopen.close()


def test_local_thumbnail_restore_lock_is_reentrant(monkeypatch):
    from threading import Thread
    from types import SimpleNamespace
    from bot.utils import local_db_utils

    # No actual file deletion or database connection; the synchronized read
    # must return even when invoked from a restore already holding the lock.
    monkeypatch.setattr(local_db_utils, "_state", SimpleNamespace(read=lambda *a: False))
    result = []
    def read():
        with local_db_utils._local_db_lock:
            result.append(local_db_utils.is_local_thumb_deleted())
    worker = Thread(target=read, daemon=True)
    worker.start()
    worker.join(1)
    assert result == [False]
