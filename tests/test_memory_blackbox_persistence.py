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
