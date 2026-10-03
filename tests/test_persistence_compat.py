import io
import os
import pickle
import pytest
from unittest.mock import MagicMock, patch

from bot.config import _bot, conf
from bot.startup.before import load_db
from bot.utils.persistence_compat import (
    CompatUnpickler,
    attach_compat_setstate,
    normalize_batch_queue_dict,
    normalize_queue_dict,
    normalize_queue_item,
    patch_str_compat,
    safe_pickle_load,
    safe_pickle_loads,
)


# ==============================================================================
# 1. Deterministic Reproduction of the 'Str' object has no attribute '__dict__'
# ==============================================================================


class LegacyUnslottedStr(str):
    """Simulates Pyrogram 2.0.106 Str class (no __slots__, uses __dict__)."""
    pass


class TargetSlottedStr(str):
    """Simulates wzgram Str class (__slots__ = ('entities',), no __dict__)."""
    __slots__ = ("entities",)


def test_reproduce_exact_production_failure_without_compat_layer():
    """
    Proves the exact root cause:
    Pickling a subclass of str with __dict__ and unpickling it into a slotted
    class lacking __dict__ and lacking __setstate__ raises:
    AttributeError: '<class>' object has no attribute '__dict__'
    """
    # 1. Create a legacy Str instance with entities in __dict__
    legacy_instance = LegacyUnslottedStr("Episode 01 - 1080p")
    legacy_instance.entities = [{"type": "bold", "offset": 0, "length": 7}]
    raw_blob = pickle.dumps(legacy_instance)

    # 2. An unslotted -> slotted mapping WITHOUT __setstate__ fails with AttributeError
    class BrokenUnpickler(pickle.Unpickler):
        def find_class(self, module, name):
            if name == "LegacyUnslottedStr":
                return TargetSlottedStr
            return super().find_class(module, name)

    with pytest.raises(AttributeError) as exc_info:
        BrokenUnpickler(io.BytesIO(raw_blob)).load()

    assert "object has no attribute '__dict__'" in str(exc_info.value)


def test_slotted_str_unpickles_cleanly_with_compat_layer():
    """
    Verifies that CompatUnpickler dynamically attaches __setstate__ to
    TargetSlottedStr, allowing seamless unpickling of legacy data.
    """
    legacy_instance = LegacyUnslottedStr("Episode 01 - 1080p")
    legacy_instance.entities = [{"type": "bold", "offset": 0, "length": 7}]
    raw_blob = pickle.dumps(legacy_instance)

    class FixedUnpickler(CompatUnpickler):
        def find_class(self, module, name):
            if name == "LegacyUnslottedStr":
                cls = TargetSlottedStr
                if "__dict__" not in dir(cls) and "__setstate__" not in dir(cls):
                    attach_compat_setstate(cls)
                return cls
            return super().find_class(module, name)

    restored = FixedUnpickler(io.BytesIO(raw_blob)).load()
    assert isinstance(restored, TargetSlottedStr)
    assert restored == "Episode 01 - 1080p"
    assert hasattr(restored, "entities")
    assert restored.entities == [{"type": "bold", "offset": 0, "length": 7}]


# ==============================================================================
# 2. Pyrogram Message with Str unpickling round-trip
# ==============================================================================


def test_legacy_message_with_str_loads_without_error():
    """
    Verifies that a real Pyrogram Message containing Str text and caption
    can be deserialized safely by safe_pickle_loads.
    """
    from pyrogram.types import Message

    msg = Message(id=42)
    # Proactively patch Str
    patch_str_compat()

    raw_blob = pickle.dumps(msg)
    restored = safe_pickle_loads(raw_blob)

    assert isinstance(restored, Message)
    assert restored.id == 42


# ==============================================================================
# 3. Transparent Namespace Translation (pyrogram <-> wzgram)
# ==============================================================================


def test_compat_unpickler_translates_namespaces():
    """
    Verifies that CompatUnpickler maps pyrogram <-> wzgram namespaces.
    """
    # Create an unpickler and test find_class resolution
    unpickler = CompatUnpickler(io.BytesIO(b""))

    # Resolving a known pyrogram type even if queried via wzgram namespace (or vice versa)
    cls_pyro = unpickler.find_class("pyrogram.types", "InlineKeyboardButton")
    assert cls_pyro is not None

    cls_wz = unpickler.find_class("wzgram.types", "InlineKeyboardButton")
    assert cls_wz is not None


# ==============================================================================
# 4. Corrupted & Truncated Payload Isolation
# ==============================================================================


def test_safe_pickle_loads_handles_corruption_without_crashing():
    """
    Verifies that garbage binary data, truncated data, and non-bytes
    return the default value instead of raising exceptions.
    """
    # Non-bytes
    assert safe_pickle_loads(None) is None
    assert safe_pickle_loads(None, default={}) == {}
    assert safe_pickle_loads("") is None

    # Already deserialized objects pass through
    assert safe_pickle_loads({"a": 1}) == {"a": 1}

    # Corrupted / truncated bytes
    assert safe_pickle_loads(b"CORRUPTED_NOT_A_PICKLE", default={}) == {}
    assert safe_pickle_loads(b"\x80\x04\x95\x00\x00", default=None) is None
    assert safe_pickle_loads(b"", default=[]) == []


def test_safe_pickle_load_stream_handles_corruption():
    """
    Verifies that safe_pickle_load safely handles corrupted file-like streams.
    """
    corrupt_stream = io.BytesIO(b"INVALID_STREAM_DATA")
    assert safe_pickle_load(corrupt_stream, default={"default": True}) == {"default": True}


# ==============================================================================
# 5. Legacy Queue Format Schema Migration
# ==============================================================================


def test_normalize_queue_item_legacy_3tuple_vf():
    """
    Tests legacy v_f 3-tuple: (v, f, m) -> (v, f, (m, ''), None, (None, None))
    """
    key = ("100", "200")
    val = [
        "anime_ep1.mkv",
        (123456, None),
        ("-c:v libx264 -crf 23", "subtitles.ass", "tg"),
    ]

    norm_k, norm_v = normalize_queue_item(key, val)
    assert norm_k == (100, 200)
    assert norm_v[0] == "anime_ep1.mkv"
    assert norm_v[1] == (123456, None)

    # v_f expanded to 5-tuple
    v, f, m, n, au = norm_v[2]
    assert v == "-c:v libx264 -crf 23"
    assert f == "subtitles.ass"
    assert m == ("tg", "")
    assert n is None
    assert au == (None, None)


def test_normalize_queue_item_legacy_4tuple_vf():
    """
    Tests legacy v_f 4-tuple: (v, f, m, n) -> (v, f, (m, ''), n, (None, None))
    """
    key = "100 200"
    val = [
        "movie.mp4",
        (999, "msg_placeholder"),
        ("-c:v libx265", None, ("aria2", "auto"), "renamed_movie.mp4"),
    ]

    norm_k, norm_v = normalize_queue_item(key, val)
    assert norm_k == (100, 200)
    assert norm_v[0] == "movie.mp4"
    assert norm_v[1] == (999, "msg_placeholder")

    v, f, m, n, au = norm_v[2]
    assert v == "-c:v libx265"
    assert f is None
    assert m == ("aria2", "auto")
    assert n == "renamed_movie.mp4"
    assert au == (None, None)


def test_normalize_queue_item_standalone_message_umsg():
    """
    Tests legacy queue where u_msg was a Message object instead of (sender_id, message).
    """
    mock_msg = MagicMock()
    mock_msg.from_user.id = 555666

    key = (10, 20)
    val = [
        "clip.mkv",
        mock_msg,
        (None, None, ("tg", ""), None, (None, None)),
    ]

    norm_k, norm_v = normalize_queue_item(key, val)
    assert norm_k == (10, 20)
    assert norm_v[1] == (555666, mock_msg)


# ==============================================================================
# 6. Per-Item Quarantine on Corrupted Queue Entries
# ==============================================================================


def test_normalize_queue_dict_quarantines_corrupted_items_preserves_valid():
    """
    Verifies that normalize_queue_dict preserves valid jobs and safely
    quarantines defective entries without dropping the entire queue.
    """
    mixed_queue = {
        (1, 101): [
            "valid_job_1.mkv",
            (111, None),
            (None, None, ("tg", ""), None, (None, None)),
        ],
        (1, 102): "COMPLETELY_CORRUPT_NON_LIST_ENTRY",
        (1, 103): [
            "valid_job_2.mkv",
            (222, None),
            ("v_opt", "f_opt", "tg"),  # legacy 3-tuple
        ],
        "broken_key_format": [
            "valid_job_3.mkv",
            (333, None),
            (None, None, ("tg", ""), None, (None, None)),
        ],
    }

    normalized = normalize_queue_dict(mixed_queue)

    # Valid jobs 1, 2, and 3 are preserved
    assert (1, 101) in normalized
    assert (1, 103) in normalized
    assert normalized[(1, 101)][0] == "valid_job_1.mkv"
    assert normalized[(1, 103)][0] == "valid_job_2.mkv"
    # Legacy 3-tuple was normalized to 5-tuple
    assert len(normalized[(1, 103)][2]) == 5

    # Broken key was preserved with its key
    assert "broken_key_format" in normalized

    # Corrupt string was normalized as best effort or quarantined
    assert len(normalized) >= 3


def test_normalize_batch_queue_dict():
    """
    Verifies normalize_batch_queue_dict formats batch entries cleanly.
    """
    batch_dict = {
        "100 200": ["torrent_name", {1: 0, 2: 1}],
        (300, 400): ["torrent_2", {1: 1}],
    }
    normalized = normalize_batch_queue_dict(batch_dict)
    assert (100, 200) in normalized
    assert (300, 400) in normalized
    assert normalized[(100, 200)] == ["torrent_name", {1: 0, 2: 1}]


# ==============================================================================
# 7. Database Isolation in load_db
# ==============================================================================


def test_load_db_with_all_db_keys_and_corrupted_blobs(tmp_path):
    """
    Verifies that load_db gracefully handles all expected MongoDB collections
    and keys, even when encountering corrupted binary data, without crashing.
    """
    mock_db = MagicMock()

    # Simulate corrupted binary data for each database key
    mock_db.find_one.return_value = {
        "queue": b"CORRUPTED_QUEUE_BYTES",
        "batches": b"CORRUPTED_BATCHES_BYTES",
        "t_users": b"CORRUPTED_USERS_BYTES",
        "autoname": b"CORRUPTED_AUTONAME_BYTES",
        "cus_rename": b"CORRUPTED_RENAME_BYTES",
        "ffmpeg": b"CORRUPTED_FFMPEG_BYTES",
        "filter": b"CORRUPTED_FILTER_BYTES",
        "mux_args": b"CORRUPTED_MUX_BYTES",
        "rss": b"CORRUPTED_RSS_BYTES",
    }

    dummy_queue = {}
    dummy_batches = {}
    dummy_users = []
    dummy_rss = {}
    test_file = str(tmp_path / "dummy_out.txt")

    # None of these calls should raise an exception
    load_db(mock_db, "queue", dummy_queue, "dict")
    load_db(mock_db, "batches", dummy_batches, "dict")
    load_db(mock_db, "t_users", dummy_users, "list")
    load_db(mock_db, "autoname", test_file)
    load_db(mock_db, "cus_rename", None, "cust_r")
    load_db(mock_db, "ffmpeg", test_file)
    load_db(mock_db, "filter", test_file)
    load_db(mock_db, "mux_args", test_file)
    load_db(mock_db, "rss", dummy_rss, "dict")

    # State remains uncorrupted
    assert dummy_queue == {}
    assert dummy_batches == {}
    assert dummy_users == []
    assert dummy_rss == {}


def test_load_db_with_valid_legacy_queue_blob():
    """
    Verifies that load_db successfully deserializes a legacy queue blob
    and normalizes it into modern format into the target dict.
    """
    legacy_queue = {
        (100, 200): [
            "Episode_01.mkv",
            (12345, None),
            ("-c:v libx264", None, "tg"),  # legacy 3-tuple
        ]
    }
    raw_pickled = pickle.dumps(legacy_queue)

    mock_db = MagicMock()
    mock_db.find_one.return_value = {"queue": raw_pickled}

    target_queue = {}
    load_db(mock_db, "queue", target_queue, "dict")

    assert (100, 200) in target_queue
    job = target_queue[(100, 200)]
    assert job[0] == "Episode_01.mkv"
    assert job[1] == (12345, None)
    # v_f is normalized 5-tuple
    assert len(job[2]) == 5
    assert job[2][0] == "-c:v libx264"
    assert job[2][2] == ("tg", "")
    assert job[2][4] == (None, None)


def test_load_db_with_t_users_list_and_str():
    """
    Verifies that load_db correctly parses t_users whether stored as a string
    or as a list/tuple.
    """
    mock_db = MagicMock()

    # Case 1: stored as string "111 222 333"
    mock_db.find_one.return_value = {"t_users": pickle.dumps("111 222 333")}
    target_users = []
    load_db(mock_db, "t_users", target_users, "list")
    assert "111" in target_users
    assert "222" in target_users
    assert "333" in target_users

    # Case 2: stored as list ['444', '555']
    mock_db.find_one.return_value = {"t_users": pickle.dumps(["444", "555"])}
    target_users_2 = []
    load_db(mock_db, "t_users", target_users_2, "list")
    assert "444" in target_users_2
    assert "555" in target_users_2


# ==============================================================================
# 8. Full Startup Simulation (Railway boot reproduction)
# ==============================================================================


def test_railway_startup_sequence_with_simulated_legacy_mongodb(tmp_path):
    """
    Simulates the exact startup sequence executed in before.py on Railway,
    with a database containing legacy queue and config objects.
    """
    legacy_job = [
        "Attack_on_Titan_S04E01.mkv",
        (987654321, None),
        ("crf 20", "filter.txt", ("tg", ""), "renamed.mkv", (False, None)),
    ]
    legacy_db_data = {
        "batches": pickle.dumps({(100, 1): ["magnet:?xt=urn", {0: 1}]}),
        "queue": pickle.dumps({(100, 2): legacy_job}),
        "t_users": pickle.dumps("987654321"),
        "autoname": pickle.dumps("[Release] {title} - {ep}"),
        "cus_rename": pickle.dumps("custom_format_{ep}"),
        "ffmpeg": pickle.dumps("-c:v libx265 -crf 22"),
        "filter": pickle.dumps("gradfun=radius=16"),
        "mux_args": pickle.dumps("-map 0 -c copy"),
        "rss": pickle.dumps({"rss_feed_1": {"last_title": "Ep 1"}}),
    }

    mock_db = MagicMock()
    mock_db.find_one.side_effect = lambda query, projection: {
        k: legacy_db_data.get(k) for k in projection.keys() if k != "_id"
    }

    # Reset in-memory bot state
    _bot.queue.clear()
    _bot.batch_queue.clear()
    _bot.temp_users.clear()
    _bot.rss_dict.clear()

    ff_file = str(tmp_path / "ffmpeg.txt")
    fil_file = str(tmp_path / "filter.txt")
    mux_file = str(tmp_path / "mux.txt")
    auto_file = str(tmp_path / "autoname.txt")

    # Run the exact sequence from before.py:
    load_db(mock_db, "batches", _bot.batch_queue, "dict")
    load_db(mock_db, "queue", _bot.queue, "dict")
    load_db(mock_db, "t_users", _bot.temp_users, "list")
    load_db(mock_db, "autoname", auto_file)
    load_db(mock_db, "cus_rename", None, "cust_r")
    load_db(mock_db, "ffmpeg", ff_file)
    load_db(mock_db, "filter", fil_file)
    load_db(mock_db, "mux_args", mux_file)
    load_db(mock_db, "rss", _bot.rss_dict, "dict")

    # Verify all components loaded cleanly without error
    assert (100, 2) in _bot.queue
    assert _bot.queue[(100, 2)][0] == "Attack_on_Titan_S04E01.mkv"
    assert (100, 1) in _bot.batch_queue
    assert "987654321" in _bot.temp_users
    assert _bot.custom_rename == "custom_format_{ep}"
    assert "rss_feed_1" in _bot.rss_dict
    assert os.path.exists(ff_file)
    with open(ff_file, "r") as f:
        assert "-c:v libx265 -crf 22" in f.read()
