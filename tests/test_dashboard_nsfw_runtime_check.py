"""Explicit synthetic runtime test, no media, settings changes, or active queue work."""
import asyncio
import os
from unittest.mock import AsyncMock

import pytest
from aiohttp.test_utils import TestClient, TestServer

from bot.config import _bot
from bot.utils import nsfw_visual
from bot.web import api
from bot.web.server import create_app


@pytest.fixture
async def test_client():
    async with TestClient(TestServer(create_app("synthetic-api-token"))) as client:
        yield client


async def test_nsfw_test_endpoint_is_idle_only_and_does_not_enable_settings(test_client, monkeypatch):
    auth = {"Authorization": "Bearer synthetic-api-token", "Origin": str(test_client.make_url("/").origin()), "X-Enc-Dashboard": "1"}
    monkeypatch.setattr(_bot, "nsfw_visual_mode", "off")
    monkeypatch.setattr(_bot, "content_classifier_mode", "off")
    monkeypatch.setattr(_bot, "queue", {"synthetic-pending": {}})
    monkeypatch.setattr(_bot, "paused", [])
    monkeypatch.setattr(_bot, "draining", False)
    monkeypatch.setattr(api.job_control, "active", None)
    monkeypatch.setattr(api, "is_any_stage_active", lambda: False)
    calls = []

    async def probe(mode, idle):
        calls.append((mode, idle()))
        return {"ok": idle(), "status": "ready" if idle() else "busy", "mode": mode}

    monkeypatch.setattr(nsfw_visual, "probe_runtime", probe)
    r = await test_client.post("/api/settings/nsfw-test", headers=auth, json={"mode": "thorough"})
    assert r.status == 200 and (await r.json())["status"] == "busy"
    monkeypatch.setattr(_bot, "paused", ["manual"])
    r = await test_client.post("/api/settings/nsfw-test", headers=auth, json={"mode": "thorough"})
    assert r.status == 200 and (await r.json())["status"] == "ready"
    monkeypatch.setattr(api, "is_any_stage_active", lambda: True)
    r = await test_client.post("/api/settings/nsfw-test", headers=auth, json={"mode": "balanced"})
    assert r.status == 200 and (await r.json())["status"] == "busy"
    assert calls == [("thorough", False), ("thorough", True), ("balanced", False)]
    assert _bot.nsfw_visual_mode == _bot.content_classifier_mode == "off"
    for bad in ({"mode": "off"}, {"mode": "thorough", "source": "arbitrary"}, {}):
        r = await test_client.post("/api/settings/nsfw-test", headers=auth, json=bad)
        assert r.status == 400
    assert len(calls) == 3


async def test_probe_is_idle_guarded_and_does_not_change_failure_cooldowns(monkeypatch):
    monkeypatch.setattr(nsfw_visual.importlib.util, "find_spec", lambda _: object())
    monkeypatch.setattr(nsfw_visual, "_headroom", lambda _: True)
    monkeypatch.setattr(nsfw_visual, "_failed_until", {"thorough": 12345})
    prep = AsyncMock(return_value=True)
    run = AsyncMock(return_value=[.99])
    monkeypatch.setattr(nsfw_visual, "_prepare_model_cache", prep)
    monkeypatch.setattr(nsfw_visual, "_run_worker", run)
    assert (await nsfw_visual.probe_runtime("thorough", lambda: False))["status"] == "busy"
    async with nsfw_visual._SLOT:
        assert (await nsfw_visual.probe_runtime("thorough", lambda: True))["status"] == "busy"
    prep.assert_not_awaited()
    result = await nsfw_visual.probe_runtime("thorough", lambda: True)
    assert result == {"ok": True, "status": "ready", "mode": "thorough", "cap_mib": 384}
    run.assert_awaited_once_with(None, [0], 384, "thorough")
    assert nsfw_visual._failed_until == {"thorough": 12345}
    assert not nsfw_visual._SLOT.locked()
    assert not nsfw_visual._MEDIA_SLOT.locked()
    monkeypatch.setattr(nsfw_visual, "_headroom", lambda _: False)
    assert (await nsfw_visual.probe_runtime("thorough", lambda: True))["status"] == "memory"
    assert run.await_count == 1


async def test_probe_aborts_when_queue_resumes(monkeypatch):
    monkeypatch.setattr(nsfw_visual.importlib.util, "find_spec", lambda _: object())
    monkeypatch.setattr(nsfw_visual, "_headroom", lambda _: True)
    monkeypatch.setattr(nsfw_visual, "_failed_until", {})
    idle = [True]
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def prep(*args):
        started.set()
        try:
            await asyncio.sleep(30)
        finally:
            cancelled.set()

    run = AsyncMock()
    monkeypatch.setattr(nsfw_visual, "_prepare_model_cache", prep)
    monkeypatch.setattr(nsfw_visual, "_run_worker", run)
    task = asyncio.create_task(nsfw_visual.probe_runtime("thorough", lambda: idle[0]))
    await asyncio.wait_for(started.wait(), 2)
    idle[0] = False
    result = await asyncio.wait_for(task, 2)
    assert result["status"] == "busy" and cancelled.is_set()
    run.assert_not_awaited()
    assert not nsfw_visual._SLOT.locked()
    assert not nsfw_visual._MEDIA_SLOT.locked()


@pytest.mark.parametrize("headroom", [True, False])
async def test_probe_retries_allocation_only_with_strict_headroom(monkeypatch, headroom):
    monkeypatch.setattr(nsfw_visual.importlib.util, "find_spec", lambda _: object())
    monkeypatch.setattr(nsfw_visual, "_headroom", lambda _: True)
    monkeypatch.setattr(nsfw_visual, "_retry_headroom", lambda _: headroom)
    monkeypatch.setattr(nsfw_visual, "_prepare_model_cache", AsyncMock(return_value=True))
    allocation = nsfw_visual.ModelUnavailable("runtime_setup", allocation_failure=True, stage="runtime_session")
    run = AsyncMock(side_effect=[allocation, [.01]])
    monkeypatch.setattr(nsfw_visual, "_run_worker", run)
    result = await nsfw_visual.probe_runtime("balanced", lambda: True)
    if headroom:
        assert result["status"] == "ready" and result["cap_mib"] == 512
        assert [call.args[2] for call in run.await_args_list] == [384, 512]
    else:
        assert result["status"] == "failed" and result["allocation_failure"]
        run.assert_awaited_once()


@pytest.mark.parametrize("mode,key", [("balanced", "ENC_NSFW_MODEL_PATH"), ("thorough", "ENC_NSFW_THOROUGH_MODEL_PATH")])
async def test_real_runtime_probe_works_without_media_or_setting_change(monkeypatch, mode, key):
    if not os.environ.get(key):
        pytest.skip("pinned model required")
    monkeypatch.setattr(nsfw_visual, "_headroom", lambda _: True)
    monkeypatch.setattr(nsfw_visual, "_retry_headroom", lambda _: True)
    monkeypatch.setattr(_bot, "nsfw_visual_mode", "off")
    result = await nsfw_visual.probe_runtime(mode, lambda: True)
    assert result == {"ok": True, "status": "ready", "mode": mode, "cap_mib": 384}
    assert _bot.nsfw_visual_mode == "off"
