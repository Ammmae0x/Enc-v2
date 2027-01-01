"""A deployment-ready drain must still be idle after awaited DB work."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import bot
from bot.config import _bot
from bot.startup import after
from bot.utils import db_utils, queue_utils
from bot.workers.auto import job_control
from bot.workers.downloaders import dl_helpers


@pytest.mark.asyncio
@pytest.mark.parametrize("race", [
    "stage", "job", "delivery", "prefetch", "abtest", "pending_write",
    "unhydrated", "queue_lock", "batch_lock", "config_lock",
    "cancelled", "flush_failure", "idle",
])
async def test_finish_drain_revalidates_after_mongo_flush(monkeypatch, race):
    monkeypatch.setattr(_bot, "draining", True)
    monkeypatch.setattr(_bot, "paused", [])
    monkeypatch.setattr(_bot, "drain_owner", 7)
    monkeypatch.setattr(_bot, "abtest_active", False, raising=False)
    state = SimpleNamespace(stage=False, pending=False, unhydrated=[])
    monkeypatch.setattr(queue_utils, "is_any_stage_active", lambda: state.stage)
    monkeypatch.setattr(job_control, "active", None)
    monkeypatch.setattr(job_control, "delivery_qids", lambda: [])
    monkeypatch.setattr(dl_helpers, "_cache_task", None)
    monkeypatch.setattr(db_utils, "reconcile_queue_writes", AsyncMock())
    monkeypatch.setattr(db_utils, "queue_write_pending", lambda: state.pending)
    monkeypatch.setattr(db_utils, "unhydrated_queue_stores", lambda: state.unhydrated)
    monkeypatch.setattr(after, "queue_lock", SimpleNamespace(locked=lambda: False))
    monkeypatch.setattr(bot, "batch_lock", SimpleNamespace(locked=lambda: False))
    monkeypatch.setattr(bot, "config_lock", SimpleNamespace(locked=lambda: False))
    monkeypatch.setattr(after.tele, "send_message", AsyncMock())

    async def flush():
        if race == "stage":
            state.stage = True
        elif race == "job":
            monkeypatch.setattr(job_control, "active", object())
        elif race == "delivery":
            monkeypatch.setattr(job_control, "delivery_qids", lambda: [1])
        elif race == "prefetch":
            monkeypatch.setattr(dl_helpers, "_cache_task", SimpleNamespace(done=lambda: False))
        elif race == "abtest":
            monkeypatch.setattr(_bot, "abtest_active", True)
        elif race == "pending_write":
            state.pending = True
        elif race == "unhydrated":
            state.unhydrated = ["queue"]
        elif race in ("queue_lock", "batch_lock", "config_lock"):
            target = after if race == "queue_lock" else bot
            getattr(target, race).locked = lambda: True
        elif race == "cancelled":
            monkeypatch.setattr(_bot, "draining", False)
        return race != "flush_failure"

    monkeypatch.setattr(db_utils, "flush_mongo_mirrors", flush)
    success = race == "idle"
    assert await after.finish_drain() is success
    assert ("maintenance" in _bot.paused) is success
    assert after.tele.send_message.await_count == int(success)
    if not success and race != "cancelled":
        assert _bot.draining
