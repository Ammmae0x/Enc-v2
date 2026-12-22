"""Startup model cache preparation has no media processing or extra queue wait."""
import os
from unittest.mock import AsyncMock, Mock

import pytest

from bot.utils import nsfw_visual, nsfw_visual_worker as worker


async def test_warmup_respects_mode_headroom_and_serial_guard(monkeypatch):
    monkeypatch.setattr(nsfw_visual.importlib.util, "find_spec", lambda _: object())
    monkeypatch.setattr(nsfw_visual, "_headroom", lambda _: True)
    calls = []
    async def prepare(mode, timeout):
        assert nsfw_visual._SLOT.locked()
        assert 5 <= timeout <= 25
        calls.append(mode)
        return True
    run = AsyncMock(side_effect=prepare)
    monkeypatch.setattr(nsfw_visual, "_prepare_model_cache", run)
    await nsfw_visual.warm_visual_model("off")
    assert not calls
    await nsfw_visual.warm_visual_model("balanced")
    assert calls == ["balanced"]
    await nsfw_visual.warm_visual_model("thorough")
    assert calls == ["balanced", "thorough", "balanced"]
    assert not nsfw_visual._SLOT.locked()
    async with nsfw_visual._SLOT:
        await nsfw_visual.warm_visual_model("balanced")
    monkeypatch.setattr(nsfw_visual, "_headroom", lambda _: False)
    await nsfw_visual.warm_visual_model("thorough")
    assert len(calls) == 3


async def test_warmup_total_budget_and_no_failure_cooldown(monkeypatch):
    monkeypatch.setattr(nsfw_visual.importlib.util, "find_spec", lambda _: object())
    monkeypatch.setattr(nsfw_visual, "_headroom", lambda _: True)
    monkeypatch.setattr(nsfw_visual, "_failed_until", {})
    clock = Mock(return_value=100)
    monkeypatch.setattr(nsfw_visual, "time", type("Clock", (), {"monotonic": clock}))
    async def prepare(mode, timeout):
        clock.return_value = 122
        return False
    run = AsyncMock(side_effect=prepare)
    monkeypatch.setattr(nsfw_visual, "_prepare_model_cache", run)
    await nsfw_visual.warm_visual_model("thorough")
    run.assert_awaited_once()
    assert nsfw_visual._failed_until == {}
    assert not nsfw_visual._SLOT.locked()


@pytest.mark.parametrize("mode,env", [("balanced", "ENC_NSFW_MODEL_PATH"), ("thorough", "ENC_NSFW_THOROUGH_MODEL_PATH")])
async def test_real_cache_preparation_has_no_media_input(mode, env, monkeypatch):
    if not os.environ.get(env):
        pytest.skip("local pinned model required")
    monkeypatch.setattr(nsfw_visual, "_headroom", lambda _: True)
    assert await nsfw_visual._prepare_model_cache(mode, 10) is True


def test_startup_cache_only_worker_no_decoder_or_runtime(monkeypatch, capsys):
    monkeypatch.setattr(worker.resource, "setrlimit", Mock())
    model = Mock(return_value="verified-model")
    monkeypatch.setattr(worker, "_model_path", model)
    monkeypatch.setattr(worker, "_extract", Mock(side_effect=AssertionError("unexpected media decode")))
    monkeypatch.setattr(worker, "_scores", Mock(side_effect=AssertionError("unexpected inference")))
    worker._prepare_only("thorough")
    model.assert_called_once_with("thorough")
    assert '"prepared": true' in capsys.readouterr().out
    worker.resource.setrlimit.assert_called_once_with(worker.resource.RLIMIT_AS, (128 * worker.MIB, 128 * worker.MIB))



def test_startup_warmup_only_for_enabled_visual_mode(monkeypatch):
    from types import SimpleNamespace
    from bot.startup import after

    settings = SimpleNamespace(content_classifier_mode="off", nsfw_visual_mode="thorough")
    monkeypatch.setattr(after, "_bot", settings)
    warm = AsyncMock()
    monkeypatch.setattr(nsfw_visual, "warm_visual_model", warm)
    def record(coro, *, name):
        coro.close()
        return name
    track = Mock(side_effect=record)
    monkeypatch.setattr(after, "track_background_task", track)
    assert after._start_visual_model_warmup() is None
    settings.content_classifier_mode = "detect_only"
    settings.nsfw_visual_mode = "off"
    assert after._start_visual_model_warmup() is None
    settings.nsfw_visual_mode = "thorough"
    assert after._start_visual_model_warmup() == "nsfw_model_warmup"
    warm.assert_called_once_with("thorough")
    track.assert_called_once()


async def test_cache_preparation_cancel_reaps_child(tmp_path, monkeypatch):
    import asyncio

    script = tmp_path / "worker.py"
    script.write_text("import time\ntime.sleep(30)\n")
    monkeypatch.setattr(nsfw_visual, "_WORKER", script)
    monkeypatch.setattr(nsfw_visual, "_headroom", lambda _: True)
    original = asyncio.create_subprocess_exec
    started = asyncio.Event()
    processes = []
    async def tracked(*args, **kwargs):
        proc = await original(*args, **kwargs)
        processes.append(proc)
        started.set()
        return proc
    monkeypatch.setattr(nsfw_visual.asyncio, "create_subprocess_exec", tracked)
    task = asyncio.create_task(nsfw_visual._prepare_model_cache("balanced", 20))
    await asyncio.wait_for(started.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert processes[0].returncode is not None


async def test_cache_preparation_memory_drop_reaps_child(tmp_path, monkeypatch):
    import asyncio

    script = tmp_path / "worker.py"
    script.write_text("import time\ntime.sleep(30)\n")
    monkeypatch.setattr(nsfw_visual, "_WORKER", script)
    monkeypatch.setattr(nsfw_visual, "_headroom", lambda _: False)
    original = asyncio.create_subprocess_exec
    processes = []
    async def tracked(*args, **kwargs):
        proc = await original(*args, **kwargs)
        processes.append(proc)
        return proc
    monkeypatch.setattr(nsfw_visual.asyncio, "create_subprocess_exec", tracked)
    with pytest.raises(nsfw_visual.WorkerMemoryPressure):
        await asyncio.wait_for(nsfw_visual._prepare_model_cache("thorough", 20), 2)
    assert processes[0].returncode is not None
