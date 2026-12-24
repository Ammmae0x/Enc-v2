"""Timeline accounting must retain exact bounds while avoiding a full re-encode."""

import json

import pytest

from bot.utils import job_timeline


@pytest.fixture
def memory_store(monkeypatch):
    job_timeline.reset_memory()
    monkeypatch.setattr(job_timeline, "_loaded", True)
    yield
    job_timeline.reset_memory()


def encoded_bytes(rows):
    return len(json.dumps(rows, separators=(",", ":")).encode("utf-8"))


def event(job, *, meta=None, ts=1000, persist=False):
    return job_timeline.record_event(
        job, "encoded", meta=meta, ts=ts, enabled=True, persist=persist,
        detail="é" * 20,
    )


def test_one_owned_row_reencoded_after_update(memory_store, monkeypatch):
    for i in range(120):
        event(str(i), meta={"name": f"Fixture {i}"})
    original = json.dumps
    count = 0

    def track(*args, **kwargs):
        nonlocal count
        count += 1
        return original(*args, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(job_timeline.json, "dumps", track)
        event("5", ts=1001)
    assert count == 1
    assert len(job_timeline.list_timelines(500)) == 120


def test_exact_byte_cap_and_lru_eviction(memory_store, monkeypatch):
    for i in range(5):
        event(str(i), meta={"name": "é" * (i + 1)}, ts=1000 + i)
    event("1", ts=1005)
    rows = list(job_timeline._jobs.values())
    assert [row["job_id"] for row in rows] == ["0", "2", "3", "4", "1"]
    cap = encoded_bytes(rows[-3:])
    monkeypatch.setattr(job_timeline, "MAX_STORE_BYTES", cap)
    # Explicit full trim still supports exact equality at the cap.
    job_timeline._trim_store_locked()
    assert list(job_timeline._jobs.values()) == rows[-3:]
    assert encoded_bytes(list(job_timeline._jobs.values())) == cap
    event("new", ts=1006)
    assert encoded_bytes(list(job_timeline._jobs.values())) <= cap
    assert list(job_timeline._jobs)[-1] == "new"


def test_mutable_legacy_metadata_is_remeasured(memory_store, monkeypatch):
    alias = ["small"]
    event("legacy", meta={"name": alias})
    event("owned")
    monkeypatch.setattr(job_timeline, "MAX_STORE_BYTES", encoded_bytes(list(job_timeline._jobs.values())) + 50)
    alias.append("x" * 2000)
    event("owned", ts=1001)
    assert job_timeline.get_timeline("legacy") is None
    assert list(job_timeline._jobs) == ["owned"]


def test_snapshot_cannot_change_owned_event_or_history_link(memory_store):
    job_timeline.record_event("job", "delivered", meta={"history_id": "result", "preset": "p1"},
                              ts=1000, enabled=True)
    snap = job_timeline.get_timeline("result")
    snap["events"][0]["stage"] = "false"
    snap["meta"]["history_ids"].append("wrong")
    snap["meta"]["preset"] = "fake"
    again = job_timeline.get_timeline("result")
    assert again["events"][0]["stage"] == "delivered"
    assert again["meta"]["history_ids"] == ["result"]
    assert again["meta"]["preset"] == "p1"


def test_persisted_bytes_and_hydrated_legacy_rows_remain_exact(memory_store, monkeypatch):
    event("saved", meta={"name": "legacy"})
    saved = json.loads(json.dumps(list(job_timeline._jobs.values())))
    job_timeline.reset_memory()
    monkeypatch.setattr("bot.utils.media_report_store.read_media_store", lambda *_: (True, saved))
    commits = []
    monkeypatch.setattr(job_timeline.local_db_utils, "_commit",
                        lambda **stores: commits.append(json.dumps(stores[job_timeline.STORE_KEY], separators=(",", ":"))) or True)
    # Hydrated rows remain compatible with legacy aliased data.
    assert job_timeline.get_timeline("saved")
    saved[0]["meta"]["name"] = "é" * 200
    event("another", persist=True)
    assert json.loads(commits[-1]) == list(job_timeline._jobs.values())
    assert json.loads(commits[-1])[0]["meta"]["name"] == "é" * 200
    assert len(commits[-1].encode()) <= job_timeline.MAX_STORE_BYTES


def test_owned_row_becomes_uncached_when_it_gains_a_mutable_value(memory_store, monkeypatch):
    event("legacy", meta={"name": "was scalar"})
    event("other")
    alias = ["small"]
    event("legacy", meta={"name": alias}, ts=1001)
    event("other", ts=1002)
    monkeypatch.setattr(job_timeline, "MAX_STORE_BYTES", encoded_bytes(list(job_timeline._jobs.values())) + 50)
    # Mutation through a returned snapshot has always remained observable for
    # legacy nested metadata; it must not leave an out-of-date byte count.
    job_timeline.get_timeline("legacy")["meta"]["name"].append("x" * 2000)
    assert alias[-1] == "x" * 2000
    event("other", ts=1003)
    assert list(job_timeline._jobs) == ["other"]


def test_failed_serialization_does_not_reuse_old_size(memory_store):
    event("legacy", meta={"name": "scalar"})
    with pytest.raises(TypeError):
        event("legacy", meta={"name": {"not-json"}}, ts=1001)
    event("legacy", meta={"name": "repaired"}, ts=1002)
    assert job_timeline.get_timeline("legacy")["meta"]["name"] == "repaired"
    assert encoded_bytes(list(job_timeline._jobs.values())) <= job_timeline.MAX_STORE_BYTES


def test_incremental_eviction_matches_full_serialized_reference(memory_store, monkeypatch):
    from collections import OrderedDict

    monkeypatch.setattr(job_timeline, "MAX_JOBS", 12)
    monkeypatch.setattr(job_timeline, "MAX_STORE_BYTES", 3200)
    expected = OrderedDict()
    for i in range(120):
        jid = str((i * 7) % 19)
        snapshot = event(jid, meta={"name": "é" * (i % 30), "crf": i % 32}, ts=1000 + i)
        expected[jid] = snapshot
        expected.move_to_end(jid)
        while len(expected) > job_timeline.MAX_JOBS:
            expected.popitem(last=False)
        while expected and encoded_bytes(list(expected.values())) > job_timeline.MAX_STORE_BYTES:
            expected.popitem(last=False)
        assert list(job_timeline._jobs.values()) == list(expected.values())
        assert encoded_bytes(list(job_timeline._jobs.values())) <= job_timeline.MAX_STORE_BYTES
