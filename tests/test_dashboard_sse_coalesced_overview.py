"""Concurrent SSE subscribers can share in-progress overview work."""

import asyncio
import json
import threading

from aiohttp.test_utils import TestClient, TestServer

from bot.web import api
from bot.web.server import create_app


async def test_concurrent_sse_bootstraps_share_one_overview(monkeypatch):
    release = threading.Event()
    entered = threading.Event()
    calls = []

    def overview():
        calls.append(1)
        entered.set()
        assert release.wait(3)
        return {"queue_length": 15, "uptime_seconds": 12}

    monkeypatch.setattr(api, "overview", overview)
    secret = "stage2-dashboard-fixture"
    async with TestClient(TestServer(create_app(secret))) as client:
        try:
            responses = await asyncio.gather(
                *[
                    client.get(
                        "/api/stream?once=1",
                        headers={"Authorization": "Bearer " + secret},
                    )
                    for _ in range(4)
                ]
            )
            assert all(response.status == 200 for response in responses)
            assert await asyncio.to_thread(entered.wait, 2)
            await asyncio.sleep(0)
        finally:
            release.set()
        texts = await asyncio.gather(*(response.text() for response in responses))
        assert len(calls) == 1
        for payload in texts:
            event = payload.split("\n\n")[0]
            assert event.startswith("event: overview\n")
            assert json.loads(event.split("data: ", 1)[1])["queue_length"] == 15
        # Completed work is not a stale cache for future subscribers.
        fresh = await client.get(
            "/api/stream?once=1", headers={"Authorization": "Bearer " + secret}
        )
        await fresh.text()
        assert len(calls) == 2


async def test_cancelled_waiter_does_not_cancel_shared_snapshot(monkeypatch):
    from bot.web.server import _OverviewSampler

    entered = threading.Event()
    release = threading.Event()
    calls = []

    def overview():
        calls.append(1)
        entered.set()
        assert release.wait(3)
        return {"queue_length": 7}

    monkeypatch.setattr(api, "overview", overview)
    sampler = _OverviewSampler()
    first = asyncio.create_task(sampler.read())
    second = asyncio.create_task(sampler.read())
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        first.cancel()
        await asyncio.gather(first, return_exceptions=True)
        assert not second.done()
    finally:
        release.set()
    result = await second
    assert result["queue_length"] == 7
    assert result["sample_started"] > 0
    assert len(calls) == 1
    await sampler.close()


async def test_failed_shared_snapshot_is_not_reused(monkeypatch):
    import pytest
    from bot.web.server import _OverviewSampler

    sampler = _OverviewSampler()
    calls = []

    def overview():
        calls.append(1)
        if len(calls) == 1:
            raise OSError("fixture error")
        return {"queue_length": 1}

    monkeypatch.setattr(api, "overview", overview)
    with pytest.raises(OSError, match="fixture error"):
        await sampler.read()
    result = await sampler.read()
    assert result["queue_length"] == 1
    assert result["sample_started"] > 0
    assert len(calls) == 2
    await sampler.close()


async def test_sampler_close_releases_waiter_when_worker_is_busy(monkeypatch):
    from bot.web.server import _OverviewSampler

    entered = threading.Event()
    release = threading.Event()

    def overview():
        entered.set()
        assert release.wait(3)
        return {"queue_length": 1}

    monkeypatch.setattr(api, "overview", overview)
    sampler = _OverviewSampler()
    waiter = asyncio.create_task(sampler.read())
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        await asyncio.wait_for(sampler.close(), timeout=1)
        settled = await asyncio.gather(waiter, return_exceptions=True)
        assert isinstance(settled[0], asyncio.CancelledError)
    finally:
        release.set()
