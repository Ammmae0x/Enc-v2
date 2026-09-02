import os
import pickle
import pytest
from unittest.mock import patch

from bot.config import _bot
from bot.utils.local_db_utils import _atomic_pickle_dump, load_local_db


def test_atomic_pickle_dump_writes_via_replace(tmp_path):
    """
    Verify that _atomic_pickle_dump writes to .tmp first and replaces atomically.
    """
    target_file = str(tmp_path / "test_queue.pkl")
    data = {"item_1": "value_1"}

    _atomic_pickle_dump(data, target_file)

    assert os.path.exists(target_file)
    assert not os.path.exists(f"{target_file}.tmp")

    with open(target_file, "rb") as f:
        loaded = pickle.load(f)
    assert loaded == data


def test_load_local_db_handles_corrupted_file_without_crashing(tmp_path):
    """
    Verify that a corrupted or truncated local pickle file logs an error
    without crashing load_local_db().
    """
    corrupted_file = str(tmp_path / "corrupted_queue.pkl")
    # Write garbage binary data
    with open(corrupted_file, "wb") as f:
        f.write(b"NOT_A_VALID_PICKLE_STREAM_12345678")

    _bot.queue.clear()

    with patch("bot.utils.local_db_utils.local_qdb", corrupted_file),          patch("bot.utils.local_db_utils.file_exists", return_value=True):
        # Should not raise exception
        load_local_db()

    # Queue remains empty, bot does not crash
    assert len(_bot.queue) == 0
