"""The read-only preset catalog I/O must not block bot queue mutations."""

import asyncio
import threading

import pytest

from bot.web import api


@pytest.mark.asyncio
async def test_queue_snapshot_does_not_hold_queue_lock_while_reading_presets(monkeypatch):
    entered = threading.Event()
    release = threading.Event()
    monkeypatch.setattr(api, "queue_lock", asyncio.Lock())

    def slow_presets():
        entered.set()
        if not release.wait(3):
            raise RuntimeError("fixture did not release catalog read")
        return ["hevc"]

    monkeypatch.setattr(api, "list_preset_names", slow_presets)
    pending = asyncio.create_task(api.snapshot("/api/queue", {}))
    try:
        assert await asyncio.to_thread(entered.wait, 1)
        # The preset catalog is still blocked, but queue operations should be free.
        await asyncio.wait_for(api.queue_lock.acquire(), timeout=0.3)
        api.queue_lock.release()
    finally:
        release.set()
        snapshot = await pending

    assert snapshot["presets"] == ["hevc"]
