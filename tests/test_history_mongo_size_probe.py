"""History admission only needs serialized length, not a retained byte payload."""

import pickle

import pytest

from bot.utils import db_utils


@pytest.mark.parametrize("value", [
    {},
    {"records": [{"name": "neutral 🎞", "input_bytes": 123}]},
    {"raw": b"a" * 150000, "text": "é" * 90000},
    {"entries": [{"n": i, "values": list(range(100))} for i in range(2000)]},
])
def test_history_pickle_size_matches_actual_payload(value):
    assert db_utils._pickle_size(value) == len(pickle.dumps(value))


def test_history_pickle_size_counts_shared_references_and_cycles():
    nested = {"name": "repeated"}
    value = {"records": [nested] * 1000}
    nested["parent"] = value
    assert db_utils._pickle_size(value) == len(pickle.dumps(value))


def test_oversized_history_drops_captions_without_touching_source(monkeypatch):
    source = {
        "records": [{"n": i} for i in range(300)],
        "seen_unique_ids": {
            str(i): {"variants": {"v": {"caption": str(i) + "c" * 1000, "id": i}}}
            for i in range(20)
        },
    }
    expected = {
        "records": list(source["records"]),
        "seen_unique_ids": {
            str(i): {"variants": {"v": {"id": i}}} for i in range(20)
        },
    }
    monkeypatch.setattr(db_utils, "_MAX_MONGO_HISTORY_BYTES", len(pickle.dumps(expected)))
    assert db_utils._trim_history_for_mongo(source) == expected
    assert all("caption" in x["variants"]["v"] for x in source["seen_unique_ids"].values())


def test_trim_size_checks_do_not_build_full_pickled_byte_strings(monkeypatch):
    source = {
        "records": [{"text": str(i) + "x" * 200} for i in range(500)],
        "seen_unique_ids": {str(i): {"n": "x" * 20 + str(i)} for i in range(200)},
    }
    source_bytes = pickle.dumps(source)
    monkeypatch.setattr(db_utils, "_MAX_MONGO_HISTORY_BYTES", 45000)

    def forbidden(*args, **kwargs):
        pytest.fail("size probe materialized a complete pickle")

    monkeypatch.setattr(db_utils, "_pickle_fields", forbidden)
    result = db_utils._trim_history_for_mongo(source)
    assert len(pickle.dumps(result)) <= 45000
    assert pickle.dumps(source) == source_bytes
