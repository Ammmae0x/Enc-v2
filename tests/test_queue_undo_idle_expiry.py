"""The ten-minute undo store must expire even when the bot is idle."""

import asyncio

import pytest

from bot.utils import queue_query as q


@pytest.fixture(autouse=True)
def clear_undo():
    q.clear_queue_undo_snapshot()
    yield
    q.clear_queue_undo_snapshot()


async def test_idle_undo_snapshot_expires_without_another_lookup(monkeypatch):
    monkeypatch.setattr(q, "_UNDO_TTL_S", 0.02, raising=False)
    q.save_queue_undo_snapshot({1: ["neutral.mkv"]}, {1: {"notes": ["x"] * 100}}, "test")
    assert q._UNDO_SNAPSHOT is not None
    await asyncio.sleep(0.08)
    # Deliberately do not call peek/pop or memory reclamation.
    assert q._UNDO_SNAPSHOT is None


async def test_new_undo_snapshot_gets_its_own_expiry(monkeypatch):
    monkeypatch.setattr(q, "_UNDO_TTL_S", 0.02, raising=False)
    q.save_queue_undo_snapshot({1: ["old.mkv"]}, {}, "old")
    monkeypatch.setattr(q, "_UNDO_TTL_S", 10.0, raising=False)
    second = q.save_queue_undo_snapshot({2: ["new.mkv"]}, {}, "new")
    await asyncio.sleep(0.08)
    assert q._UNDO_SNAPSHOT is second
    assert q._UNDO_EXPIRY_HANDLE is not None
    assert not q._UNDO_EXPIRY_HANDLE.cancelled()


async def test_repeated_saves_and_clear_do_not_leave_live_expiry_callbacks(monkeypatch):
    monkeypatch.setattr(q, "_UNDO_TTL_S", 10.0, raising=False)
    handles = []
    for idx in range(32):
        q.save_queue_undo_snapshot({idx: ["neutral.mkv"]}, {}, "test")
        handles.append(q._UNDO_EXPIRY_HANDLE)
    assert all(handle.cancelled() for handle in handles[:-1])
    assert not handles[-1].cancelled()
    q.clear_queue_undo_snapshot()
    assert handles[-1].cancelled()
    assert q._UNDO_EXPIRY_HANDLE is None


async def test_stale_expiry_cannot_clear_replacement_and_pop_cancels_timer(monkeypatch):
    monkeypatch.setattr(q, "_UNDO_TTL_S", 10.0)
    from bot.utils import telemetry

    monkeypatch.setattr(telemetry, "read_container_memory", lambda **_: {"pressure_pct": 20.0})
    old = q.save_queue_undo_snapshot({1: ["old.mkv"]}, {}, "old")
    current = q.save_queue_undo_snapshot({2: ["new.mkv"]}, {}, "new")
    handle = q._UNDO_EXPIRY_HANDLE
    q._expire_undo_snapshot(old["seq"])
    assert q._UNDO_SNAPSHOT is current
    assert q._UNDO_EXPIRY_HANDLE is handle
    assert q.pop_queue_undo_snapshot() is current
    assert q._UNDO_SNAPSHOT is None
    assert handle.cancelled()
    assert q._UNDO_EXPIRY_HANDLE is None
