"""Regression tests for ambiguous MongoDB mirror errors and thumbnail sentinel clearing."""

from __future__ import annotations

import base64
import pickle
from unittest.mock import patch

import pytest
from pymongo.errors import ConnectionFailure, ExecutionTimeout, ServerSelectionTimeoutError, WriteConcernError

from bot.utils import db_utils, local_db_utils
from bot.utils.sqlite_state import State


def _reset_mongo_seqs():
    with db_utils._mongo_store_seq_lock:
        db_utils._mongo_store_seq.clear()
        db_utils._mongo_store_latest.clear()
        db_utils._mongo_store_written_seq.clear()


@pytest.mark.parametrize(
    "exc_factory",
    [
        lambda: ConnectionFailure("dropped after primary commit"),
        lambda: WriteConcernError("write concern timeout", code=64),
        lambda: ExecutionTimeout("maxTimeMS expired", code=50),
    ],
)
def test_commit_retains_sqlite_on_ambiguous_mongo_error(tmp_path, monkeypatch, exc_factory):
    state = State(str(tmp_path / "bot_state.sqlite3"), {})
    orig_state, orig_closed = local_db_utils._state, local_db_utils._sqlite_closed
    orig_unhyd = set(local_db_utils._unhydrated_mongo_stores)
    local_db_utils._state = state
    local_db_utils._sqlite_closed = False
    local_db_utils._unhydrated_mongo_stores.clear()
    _reset_mongo_seqs()
    remote_doc = {}

    class AmbiguousFilterDB:
        def update_one(self, _query, update, upsert=False):
            remote_doc.update(update["$set"])
            raise exc_factory()

    monkeypatch.setattr(db_utils, "database", "mongodb://stub")
    monkeypatch.setattr(db_utils, "filterdb", AmbiguousFilterDB())
    try:
        state.write(webhooks={"v": 0})
        assert local_db_utils._commit(webhooks={"v": 1}) is False
        assert state.read("webhooks") == {"v": 1}
        assert pickle.loads(remote_doc["webhooks"]) == {"v": 1}
    finally:
        state.close()
        local_db_utils._state = orig_state
        local_db_utils._sqlite_closed = orig_closed
        local_db_utils._unhydrated_mongo_stores.clear()
        local_db_utils._unhydrated_mongo_stores.update(orig_unhyd)
        _reset_mongo_seqs()


def test_commit_rolls_back_sqlite_on_definite_server_selection_timeout(tmp_path, monkeypatch):
    """Negative control: pre-send ServerSelectionTimeoutError still rolls back SQLite."""
    state = State(str(tmp_path / "bot_state.sqlite3"), {})
    orig_state, orig_closed = local_db_utils._state, local_db_utils._sqlite_closed
    orig_unhyd = set(local_db_utils._unhydrated_mongo_stores)
    local_db_utils._state = state
    local_db_utils._sqlite_closed = False
    local_db_utils._unhydrated_mongo_stores.clear()
    _reset_mongo_seqs()

    class UnreachableFilterDB:
        def update_one(self, _query, _update, upsert=False):
            raise ServerSelectionTimeoutError("no primary selected")

    monkeypatch.setattr(db_utils, "database", "mongodb://stub")
    monkeypatch.setattr(db_utils, "filterdb", UnreachableFilterDB())
    try:
        state.write(webhooks={"v": 0})
        assert local_db_utils._commit(webhooks={"v": 1}) is False
        assert state.read("webhooks") == {"v": 0}
    finally:
        state.close()
        local_db_utils._state = orig_state
        local_db_utils._sqlite_closed = orig_closed
        local_db_utils._unhydrated_mongo_stores.clear()
        local_db_utils._unhydrated_mongo_stores.update(orig_unhyd)
        _reset_mongo_seqs()


def test_restore_thumb_returns_false_when_sentinel_clear_fails(tmp_path):
    thumb_path = tmp_path / "thumb.jpg"
    payload = {"image_b64": base64.b64encode(b"JPEGDATA").decode("ascii")}
    with patch.object(local_db_utils, "clear_local_thumb_deleted", return_value=False):
        assert local_db_utils.restore_thumb_from_payload(payload, str(thumb_path)) is False
    assert thumb_path.read_bytes() == b"JPEGDATA"


def test_restore_thumb_returns_true_when_sentinel_cleared(tmp_path):
    thumb_path = tmp_path / "thumb.jpg"
    payload = {"image_b64": base64.b64encode(b"JPEGDATA").decode("ascii")}
    with patch.object(local_db_utils, "clear_local_thumb_deleted", return_value=True):
        assert local_db_utils.restore_thumb_from_payload(payload, str(thumb_path)) is True
    assert thumb_path.read_bytes() == b"JPEGDATA"
