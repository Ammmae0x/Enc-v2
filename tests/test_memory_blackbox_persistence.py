"""The memory blackbox must distinguish buffered from durable samples."""

from collections import deque
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from bot.utils import memory_forensics as bb, telemetry


@pytest.fixture(autouse=True)
def isolated_blackbox(monkeypatch):
    monkeypatch.setattr(bb, "_blackbox", deque(maxlen=bb.BLACKBOX_MAXLEN))
    monkeypatch.setattr(bb, "_last_sample_mono", 0.0)
    monkeypatch.setattr(bb, "_last_persist_mono", 0.0)
    monkeypatch.setattr(bb, "_persisting", False, raising=False)
    monkeypatch.setattr(bb, "_last_oom_kill", None)
    monkeypatch.setattr(bb, "_persisted_snapshot", None)
    monkeypatch.setattr(telemetry, "read_process_counts", lambda: (0, 0))


def hot():
    return {"pressure_pct": 90.0, "available_bytes": 100 * 1024**2}


def test_failed_write_retains_last_durable_snapshot(monkeypatch):
    previous = {"updated_at": 1, "trigger": "previous", "samples": [{"ts": 1}]}
    monkeypatch.setattr(bb, "_persisted_snapshot", previous)
    attempts = []
    monkeypatch.setattr(
        bb, "_persist_blackbox_snapshot", lambda snapshot: attempts.append(snapshot) or False
    )
    result = bb.record_blackbox_sample(hot(), now_mono=100.0)
    assert result["persisted"] is False
    assert bb.get_persisted_blackbox() == previous
    assert len(bb._blackbox) == 1
    bb.record_blackbox_sample(hot(), now_mono=110.0)
    assert len(attempts) == 1

    monkeypatch.setattr(
        bb, "_persist_blackbox_snapshot", lambda snapshot: attempts.append(snapshot) or True
    )
    result = bb.record_blackbox_sample(hot(), now_mono=160.0)
    assert result["persisted"] is True
    assert bb.get_persisted_blackbox() == attempts[-1]
    assert len(attempts[-1]["samples"]) == 3


def test_inflight_write_is_not_reported_as_persisted_or_overlapped(monkeypatch):
    previous = {"updated_at": 1, "trigger": "previous", "samples": [{"ts": 1}]}
    monkeypatch.setattr(bb, "_persisted_snapshot", previous)
    entered, release = Event(), Event()
    attempts = []

    def write(snapshot):
        attempts.append(snapshot)
        entered.set()
        assert release.wait(5)
        return True

    monkeypatch.setattr(bb, "_persist_blackbox_snapshot", write)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(bb.record_blackbox_sample, hot(), now_mono=100.0)
        try:
            assert entered.wait(5)
            # Readers can retrieve the prior durable snapshot without waiting
            # on storage; a later sample also must not overlap the write.
            assert bb.get_persisted_blackbox() == previous
            second = pool.submit(bb.record_blackbox_sample, hot(), now_mono=170.0)
            assert second.result(timeout=2)["persisted"] is False
            assert len(attempts) == 1
        finally:
            release.set()
        assert first.result(timeout=5)["persisted"] is True
    assert bb.get_persisted_blackbox() == attempts[0]
    assert len(bb._blackbox) == 2


def test_first_inflight_write_is_not_visible(monkeypatch):
    def write(snapshot):
        assert bb.get_persisted_blackbox() is None
        return True

    monkeypatch.setattr(bb, "_persist_blackbox_snapshot", write)
    assert bb.record_blackbox_sample(hot(), now_mono=100.0)["persisted"] is True
    assert bb.get_persisted_blackbox()["trigger"] == "pressure_pct=90.0"


def test_unexpected_write_error_releases_inflight_guard(monkeypatch):
    def error(snapshot):
        raise RuntimeError("simulated storage failure")

    monkeypatch.setattr(bb, "_persist_blackbox_snapshot", error)
    with pytest.raises(RuntimeError, match="simulated storage failure"):
        bb.record_blackbox_sample(hot(), now_mono=100.0)
    monkeypatch.setattr(bb, "_persist_blackbox_snapshot", lambda snapshot: True)
    assert bb.record_blackbox_sample(hot(), now_mono=160.0)["persisted"] is True


def test_storage_read_crossing_failed_write_is_not_reported(monkeypatch):
    from bot.utils import local_db_utils

    class State:
        def read(self, key):
            assert key == bb.STORE_KEY
            result = bb.record_blackbox_sample(hot(), now_mono=100.0)
            assert result["persisted"] is False
            # Model a read that caught the local row before mirror rollback.
            return {"samples": [{"ts": 2}]}

    monkeypatch.setattr(local_db_utils, "_get_state_status", lambda: (State(), False))
    monkeypatch.setattr(bb, "_persist_blackbox_snapshot", lambda snapshot: False)
    assert bb.get_persisted_blackbox() is None


MIB = 1024**2


def _cache_dominated():
    return {
        "source": "cgroup_v2", "explicit_limit": True, "stat_complete": True,
        "limit_bytes": 954 * MIB, "raw_used_bytes": 900 * MIB,
        "used_bytes": 510 * MIB, "available_bytes": 444 * MIB,
        "pressure_pct": 53.5,
        "stat": {"anon": 420 * MIB, "file": 450 * MIB,
                 "inactive_file": 390 * MIB, "shmem": 12 * MIB},
    }


def test_raw_cache_breakdown_does_not_trigger_additional_persistence(monkeypatch):
    def unexpected_write(_snapshot):
        pytest.fail("cache-only raw pressure must not trigger a new write")

    monkeypatch.setattr(bb, "_persist_blackbox_snapshot", unexpected_write)
    sample = bb.record_blackbox_sample(_cache_dominated(), now_mono=100.0)
    assert sample["raw_used_mb"] == 900.0
    assert sample["raw_limit_mb"] == 954.0
    assert sample["used_mb"] == 510.0
    assert sample["anon_mb"] == 420.0
    assert sample["file_mb"] == 450.0
    assert sample["inactive_file_mb"] == 390.0
    assert sample["shmem_mb"] == 12.0
    assert not sample["persisted"] and not sample["triggers"]


def test_raw_breakdown_retained_at_existing_pressure_write(monkeypatch):
    writes = []
    monkeypatch.setattr(bb, "_persist_blackbox_snapshot", lambda snapshot: writes.append(snapshot) or True)
    bb.record_blackbox_sample(_cache_dominated(), now_mono=100.0)
    bb.record_blackbox_sample(hot(), now_mono=106.0)
    assert len(writes) == 1
    assert writes[0]["samples"][0]["raw_used_mb"] == 900.0
    assert writes[0]["samples"][0]["inactive_file_mb"] == 390.0


def test_incomplete_stat_is_unknown_and_zero_is_retained():
    m = _cache_dominated()
    m["stat_complete"] = False
    sample = bb.record_blackbox_sample(m, now_mono=100.0)
    assert sample["raw_used_mb"] == 900.0
    assert sample.get("file_mb") is None
    assert sample.get("inactive_file_mb") is None
    m["stat_complete"] = True
    m["stat"] = {"file": 0, "shmem": float("nan")}
    sample = bb.record_blackbox_sample(m, now_mono=106.0)
    assert sample["file_mb"] == 0.0
    assert sample["shmem_mb"] is None
    assert sample["inactive_file_mb"] is None
    host = bb.record_blackbox_sample({"source": "host", "raw_used_bytes": MIB}, now_mono=112.0)
    assert host.get("raw_used_mb") is None


def test_raw_peak_render_uses_same_sample_and_legacy_compatibility(monkeypatch):
    snapshot = {"trigger": "pressure_pct=90.0", "samples": [
        {"pct": 91.0, "anon_mb": 500.0},
        {"pct": 60.0, "anon_mb": 300.0, "raw_used_mb": 900.0, "raw_limit_mb": 954.0,
         "file_mb": 570.0, "inactive_file_mb": 350.0, "shmem_mb": 20.0},
        {"pct": 92.0, "anon_mb": 700.0, "raw_used_mb": 850.0, "raw_limit_mb": 954.0,
         "file_mb": 100.0, "inactive_file_mb": 10.0, "shmem_mb": 5.0},
    ]}
    monkeypatch.setattr(bb, "collect_memory_diagnostics", lambda: {
        "cgroup": {}, "processes": {}, "containers": {}, "blackbox_persisted": snapshot,
    })
    card, _ = bb.render_health_mem_card()
    assert "900.0 / 954.0 MiB" in card
    assert "anon 300.0, file 570.0, inactive 350.0, shmem 20.0 MiB" in card
    snapshot["samples"] = snapshot["samples"][:1]
    assert "Raw peak" not in bb.render_health_mem_card()[0]
