"""Restored diagnostic timelines must not poison the entire timeline store."""
import pytest

from bot.utils import job_timeline as timeline


@pytest.fixture
def hydrate(monkeypatch):
    timeline.reset_memory()

    def load(rows):
        monkeypatch.setattr("bot.utils.media_report_store.read_media_store", lambda *_: (True, rows))
        monkeypatch.setattr(timeline, "is_enabled", lambda: True)
        commits = []
        monkeypatch.setattr(timeline.local_db_utils, "_commit", lambda **stores: commits.append(stores) or True)
        return commits

    yield load
    timeline.reset_memory()


@pytest.mark.parametrize("events", [None, 123, {"stage": "encoded"}, "encoded", [None, "broken", 7]])
def test_corrupt_events_recover_without_discarding_other_jobs(hydrate, events):
    raw = [{"job_id": "bad", "meta": {"preset": "fixture"}, "events": events},
           {"job_id": "good", "meta": {}, "events": [{"stage": "queued", "ts": 1}]}]
    commits = hydrate(raw)
    assert timeline.get_timeline("bad")["events"] == []
    assert timeline.get_timeline("good")["events"] == [{"stage": "queued", "ts": 1}]
    assert len(timeline.list_timelines()) == 2
    result = timeline.record_event("bad", "encoded", enabled=True, persist=True, ts=2)
    assert result["events"] == [{"stage": "encoded", "ts": 2.0}]
    assert result["meta"] == {"preset": "fixture"}
    assert raw[0]["events"] is events
    assert len(commits[-1][timeline.STORE_KEY]) == 2


def test_missing_events_and_malformed_meta_repaired_on_hydration(hydrate):
    raw = [{"job_id": "legacy", "meta": 5}]
    commits = hydrate(raw)
    assert timeline.flush()
    assert commits[-1][timeline.STORE_KEY] == [{"job_id": "legacy", "meta": {}, "events": []}]
    assert timeline.record_event("legacy", "queued", enabled=True, ts=1)["events"] == [
        {"stage": "queued", "ts": 1.0},
    ]


def test_hydration_keeps_latest_valid_events_in_order_without_mutating_input(hydrate):
    events = [{"stage": "encoded", "ts": i} for i in range(100)]
    original = [None, *events, "broken"]
    raw = [{"job_id": "legacy", "meta": {}, "events": original}]
    hydrate(raw)
    assert timeline.get_timeline("legacy")["events"] == events[-timeline.MAX_EVENTS_PER_JOB:]
    assert raw[0]["events"] is original
    assert len(original) == 102
    updated = timeline.record_event("legacy", "delivered", enabled=True, ts=101)
    assert len(updated["events"]) == timeline.MAX_EVENTS_PER_JOB
    assert updated["events"][-1]["stage"] == "delivered"


def test_large_legacy_event_list_retains_job_under_store_byte_cap(hydrate):
    # The row was larger than the whole store and used to evict itself.
    events = [{"stage": "encoded", "ts": i, "detail": "x" * 120} for i in range(5000)]
    hydrate([{"job_id": "legacy", "meta": {}, "events": events}])
    assert timeline.get_timeline("legacy")["events"] == events[-timeline.MAX_EVENTS_PER_JOB:]
    assert len(events) == 5000
    assert len(timeline.json.dumps(list(timeline._jobs.values()), separators=(",", ":")).encode()) <= timeline.MAX_STORE_BYTES


@pytest.mark.parametrize("limit", [1, 2, 0, 40, 500])
def test_report_projection_matches_existing_snapshot_without_aliases(hydrate, limit):
    import json

    raw = [
        {"job_id": "older", "meta": {"history_ids": ["old", "", "old"], "history_id": "latest",
                                      "nested": {"values": [float("inf"), 1]}},
         "events": [{"stage": "delivered", "history_id": "latest",
                     "legacy": {"values": [float("-inf"), 2]}}],
         "legacy_field": {"values": [float("nan"), 3]}},
        {"job_id": "newer", "meta": {"history_id": "latest"}, "events": []},
    ]
    hydrate(raw)
    expected = timeline._report_json_safe(timeline.list_timelines(limit))
    report = timeline.snapshot(limit)
    assert report["available"] is True
    assert json.dumps(report["items"], allow_nan=False) == json.dumps(expected, allow_nan=False)

    expected_item = timeline._report_json_safe(timeline.get_timeline("latest"))
    detail = timeline.snapshot(job_id=" latest ")["items"][0]
    assert json.dumps(detail, allow_nan=False) == json.dumps(expected_item, allow_nan=False)
    assert detail["job_id"] == "older"
    assert detail["meta"]["history_ids"] == ["old", "latest"]
    assert detail["meta"]["nested"]["values"] == [None, 1]
    assert detail["events"][0]["legacy"]["values"] == [None, 2]
    assert detail["legacy_field"]["values"] == [None, 3]

    detail["meta"]["history_ids"].append("wrong")
    detail["meta"]["nested"]["values"].append("wrong")
    detail["events"][0]["legacy"]["values"].append("wrong")
    detail["legacy_field"]["values"].append("wrong")
    assert timeline.snapshot(job_id="latest")["items"] == [expected_item]
    assert timeline.snapshot(job_id=" ")["items"] == []
    assert timeline.snapshot(job_id="x" * 65)["items"] == []
    assert timeline.snapshot(job_id="missing")["items"] == []
