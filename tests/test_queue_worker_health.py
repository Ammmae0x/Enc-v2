"""Queue liveness recovery must not interrupt media or unsettled writes."""
from unittest.mock import Mock

import pytest

from bot.config import _bot
from bot.startup import after
from bot.utils import db_utils
from bot.workers.auto import job_control, pipeline


@pytest.fixture
def safe_boundary(monkeypatch):
    monkeypatch.setattr(after, "_terminating", False)
    monkeypatch.setattr(_bot, "started", True)
    monkeypatch.setattr(_bot, "shutting_down", False)
    monkeypatch.setattr(_bot, "paused", [])
    monkeypatch.setattr(_bot, "draining", False)
    monkeypatch.setattr(_bot, "pause_after_current", False)
    monkeypatch.setattr(_bot, "abtest_active", False, raising=False)
    monkeypatch.setattr(after, "_queue_worker_task", None)
    monkeypatch.setattr(after, "_find_queue_worker_tasks", lambda: [])
    monkeypatch.setattr(job_control, "active", None)
    monkeypatch.setattr(job_control, "delivery_qids", lambda: frozenset())
    monkeypatch.setattr(pipeline, "upload_pipeline", Mock(is_active=False))
    monkeypatch.setattr(db_utils, "queue_write_pending", lambda: False)
    monkeypatch.setattr(db_utils, "unhydrated_queue_stores", lambda: [])
    started = []

    def start(coro, *, name):
        coro.close()
        started.append(name)
        return Mock()

    monkeypatch.setattr(after, "track_background_task", start)
    return {"state": {}, "started": started}


def test_worker_requires_two_observations_and_rate_limits_rearm(safe_boundary):
    state, started = safe_boundary["state"], safe_boundary["started"]
    tick = after._queue_worker_health_tick
    assert tick(state, 100) == "observing"
    assert tick(state, 109) == "observing"
    assert tick(state, 110) == "rearmed"
    assert started == ["queue_worker"]
    assert tick(state, 120) == "observing"
    assert tick(state, 130) == "cooldown"
    assert started == ["queue_worker"]


@pytest.mark.parametrize("blocked", ["paused", "draining", "active_stage", "upload", "pending_write", "unhydrated"])
def test_recovery_refuses_unsafe_boundary(safe_boundary, monkeypatch, blocked):
    if blocked == "paused":
        monkeypatch.setattr(_bot, "paused", [0])
    elif blocked == "draining":
        monkeypatch.setattr(_bot, "draining", True)
    elif blocked == "active_stage":
        monkeypatch.setattr(job_control, "active", object())
    elif blocked == "upload":
        monkeypatch.setattr(pipeline, "upload_pipeline", Mock(is_active=True))
    elif blocked == "pending_write":
        monkeypatch.setattr(db_utils, "queue_write_pending", lambda: True)
    else:
        monkeypatch.setattr(db_utils, "unhydrated_queue_stores", lambda: ["queue"])
    state, started = safe_boundary["state"], safe_boundary["started"]
    assert after._queue_worker_health_tick(state, 100) == "observing"
    assert after._queue_worker_health_tick(state, 110) == "blocked"
    assert not started


def test_healthy_worker_or_shutdown_never_spawns_duplicate(safe_boundary, monkeypatch):
    state, started = safe_boundary["state"], safe_boundary["started"]
    monkeypatch.setattr(after, "_find_queue_worker_tasks", lambda: [object()])
    assert after._queue_worker_health_tick(state, 100) == "healthy"
    monkeypatch.setattr(_bot, "shutting_down", True)
    monkeypatch.setattr(after, "_find_queue_worker_tasks", lambda: [])
    assert after._queue_worker_health_tick(state, 110) == "inactive"
    assert not started
