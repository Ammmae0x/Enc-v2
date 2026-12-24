"""Configured media report storage errors must never become empty-cache writes."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from bot.utils import adaptive_brain, db_utils, job_timeline, local_db_utils, storyboard, workflow_engine


@pytest.fixture(params=("sqlite", "mongo"))
def transient_media_store(monkeypatch, request):
    collections = {
        "history_manual_tags": {"old-history": ["#keep"]},
        "workflows": [{"id": "old-workflow", "priority": 10}],
        "job_timelines": [{"job_id": "old-job", "events": [], "meta": {}}],
        "adaptive_calibration": {"old-bucket": {"count": 1, "ratio_bias": 1.0}},
    }
    modules = (adaptive_brain, job_timeline, storyboard, workflow_engine)
    for module in modules:
        module.reset_memory()
    failing = True

    def load(name, default):
        if failing:
            raise OSError("synthetic storage read failure")
        return collections.get(name, default)

    def recover():
        nonlocal failing
        failing = False

    if request.param == "sqlite":
        monkeypatch.setattr(local_db_utils, "_get_state_status", lambda: (SimpleNamespace(read=load), False))
    else:
        monkeypatch.setattr(local_db_utils, "_get_state_status", lambda: (None, False))
        monkeypatch.setattr(db_utils, "is_mongo_store_active", lambda: True)
        monkeypatch.setattr(db_utils, "read_mongo_store", load)
    write = Mock(return_value=True)
    monkeypatch.setattr(local_db_utils, "_commit", write)
    try:
        yield recover, write
    finally:
        for module in modules:
            module.reset_memory()


def test_tags_retry_and_keep_previous_collection(transient_media_store):
    recover, write = transient_media_store
    with pytest.raises(RuntimeError):
        storyboard.set_manual_tags("new-history", ["favorite"])
    write.assert_not_called()
    assert not storyboard._loaded
    recover()
    assert storyboard.set_manual_tags("new-history", ["favorite"]) == ["#favorite"]
    assert write.call_args.kwargs["history_manual_tags"] == {
        "old-history": ["#keep"], "new-history": ["#favorite"],
    }


def test_workflow_retry_does_not_overwrite_saved_rules(transient_media_store):
    recover, write = transient_media_store
    rule = {
        "id": "new-workflow", "name": "Synthetic rule", "trigger": "on_probe",
        "condition": {"field": "height", "op": ">=", "value": 1080},
        "actions": [{"type": "select_preset", "params": {"preset": "hevc_bal"}}],
    }
    with pytest.raises(RuntimeError):
        workflow_engine.save_workflow(rule)
    write.assert_not_called()
    assert not workflow_engine._loaded
    recover()
    workflow_engine.save_workflow(rule)
    assert {r["id"] for r in write.call_args.kwargs["workflows"]} == {"old-workflow", "new-workflow"}


def test_timeline_retry_does_not_flush_empty_cache(transient_media_store, monkeypatch):
    recover, write = transient_media_store
    monkeypatch.setattr(job_timeline, "is_enabled", lambda *a, **kw: True)
    assert job_timeline.record_event("new-job", "encoded", persist=True) is None
    assert not job_timeline.flush()
    write.assert_not_called()
    assert not job_timeline._loaded
    recover()
    assert job_timeline.record_event("new-job", "encoded", persist=True)
    assert {r["job_id"] for r in write.call_args.kwargs["job_timelines"]} == {"old-job", "new-job"}


def test_calibration_retry_preserves_other_buckets(transient_media_store):
    recover, write = transient_media_store
    decision = {"bucket_key": "new-bucket", "predicted_output_mb": 1.0}
    with pytest.raises(RuntimeError):
        adaptive_brain.record_actual_outcome(decision, 1048576, persist=True)
    write.assert_not_called()
    assert not adaptive_brain._loaded
    recover()
    adaptive_brain.record_actual_outcome(decision, 1048576, persist=True)
    assert set(write.call_args.kwargs["adaptive_calibration"]) == {"old-bucket", "new-bucket"}


def test_workflow_snapshot_does_not_silently_fingerprint_empty_rules(transient_media_store):
    recover, write = transient_media_store
    with pytest.raises(RuntimeError):
        workflow_engine.list_workflows(include_legacy=False)
    write.assert_not_called()
    recover()
    assert [r["id"] for r in workflow_engine.list_workflows(include_legacy=False)] == ["old-workflow"]


def test_calibration_write_failure_keeps_previous_bias(transient_media_store):
    recover, write = transient_media_store
    recover()
    decision = {"bucket_key": "new-bucket", "predicted_output_mb": 1.0}
    write.return_value = False
    with pytest.raises(RuntimeError):
        adaptive_brain.record_actual_outcome(decision, 1048576, persist=True)
    assert set(adaptive_brain._calibration) == {"old-bucket"}
    write.return_value = True
    outcome = adaptive_brain.record_actual_outcome(decision, 1048576, persist=True)
    assert outcome["samples"] == 1


def test_adaptive_prior_ignores_bad_legacy_rows_and_remuxes():
    valid = {"name": "synthetic.mkv", "input_bytes": "1000", "output_bytes": "400",
             "height": "1080", "codec": "libx265", "preset": "fast", "crf": "28"}
    priors = adaptive_brain.load_historical_priors([
        {**valid, "input_bytes": "bad"},
        {**valid, "output_bytes": float("inf")},
        {**valid, "input_bytes": True},
        {**valid, "remuxed": True, "output_bytes": "1000"},
        {**valid, "status": "failed"},
        valid,
    ])
    assert len(priors) == 1
    assert next(iter(priors.values())) == {"count": 1, "avg_ratio": 0.4, "avg_crf": 28.0}


def test_legacy_calibration_snapshot_keeps_unknown_accuracy_unknown(monkeypatch):
    monkeypatch.setattr(adaptive_brain, "_loaded", True)
    monkeypatch.setattr(adaptive_brain, "_calibration", {
        "measured": {"count": "2", "ratio_bias": "1.1", "mape_pct": "10", "updated_at": "4"},
        "old-unmeasured": {"count": 1, "ratio_bias": 1.0, "mape_pct": "bad", "updated_at": None},
        "bad": {"count": "invalid", "ratio_bias": 1.0},
    })
    report = adaptive_brain.calibration_snapshot()
    assert report["total_samples"] == 3
    assert report["buckets"] == 2
    assert report["avg_error_pct"] == 10.0
    assert report["accuracy_pct"] == 90.0
    assert report["items"][1]["mape_pct"] is None
    assert set(adaptive_brain._calibration) == {"measured", "old-unmeasured", "bad"}
