"""A worker stopped for low RAM should not look like a broken model."""
import asyncio
from unittest.mock import AsyncMock

import pytest

from bot.utils import nsfw_visual


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["balanced", "thorough"])
async def test_worker_low_memory_reports_reason_and_does_not_retry(tmp_path, monkeypatch, mode):
    worker = tmp_path / "synthetic_worker.py"
    worker.write_text("import time\ntime.sleep(30)\n")
    source = tmp_path / "synthetic.mkv"
    source.touch()
    profile = {"width": 360, "height": 640, "duration": 60}
    monkeypatch.setattr(nsfw_visual, "_WORKER", worker)
    monkeypatch.setattr(nsfw_visual, "_failed_until", {})
    monkeypatch.setattr(nsfw_visual.importlib.util, "find_spec", lambda _: object())
    # Preflight considers memory sufficient, but it drops after the child starts.
    # The subsequent preflight may be optimistic again; do not immediately spawn
    # a replacement model under that fluctuating memory pressure.
    monkeypatch.setattr(nsfw_visual, "_headroom", lambda required: required != 128)
    original = asyncio.create_subprocess_exec
    processes = []

    async def tracked(*args, **kwargs):
        proc = await original(*args, **kwargs)
        processes.append(proc)
        return proc

    monkeypatch.setattr(nsfw_visual.asyncio, "create_subprocess_exec", tracked)
    result = {}
    async with asyncio.timeout(3):
        assert await nsfw_visual.visual_score(source, profile, mode, outcome=result) is None
    assert result == {"status": "unavailable", "mode": mode, "reason": "memory"}
    assert len(processes) == 1
    assert all(proc.returncode is not None for proc in processes)
    assert nsfw_visual.time.monotonic() < nsfw_visual._failed_until[mode] < nsfw_visual.time.monotonic() + 20
    assert not nsfw_visual._SLOT.locked()
    assert not nsfw_visual._MEDIA_SLOT.locked()


@pytest.mark.asyncio
async def test_runtime_probe_reports_memory_pressure_after_worker_starts(tmp_path, monkeypatch):
    worker = tmp_path / "synthetic_worker.py"
    worker.write_text("import time\ntime.sleep(30)\n")
    monkeypatch.setattr(nsfw_visual, "_WORKER", worker)
    monkeypatch.setattr(nsfw_visual, "_prepare_model_cache", AsyncMock(return_value=True))
    monkeypatch.setattr(nsfw_visual.importlib.util, "find_spec", lambda _: object())
    monkeypatch.setattr(nsfw_visual, "_headroom", lambda required: required != 128)
    async with asyncio.timeout(3):
        result = await nsfw_visual.probe_runtime("balanced", lambda: True)
    assert result["status"] == "memory"
    assert result["ok"] is False
    assert not nsfw_visual._SLOT.locked() and not nsfw_visual._MEDIA_SLOT.locked()


@pytest.mark.asyncio
async def test_runtime_probe_reports_memory_pressure_during_cache_preparation(tmp_path, monkeypatch):
    worker = tmp_path / "cache_worker.py"
    worker.write_text("import time\ntime.sleep(30)\n")
    monkeypatch.setattr(nsfw_visual, "_WORKER", worker)
    monkeypatch.setattr(nsfw_visual.importlib.util, "find_spec", lambda _: object())
    monkeypatch.setattr(nsfw_visual, "_headroom", lambda required: required != 128)
    async with asyncio.timeout(3):
        result = await nsfw_visual.probe_runtime("thorough", lambda: True)
    assert result["status"] == "memory"
    assert result["ok"] is False
    assert not nsfw_visual._SLOT.locked() and not nsfw_visual._MEDIA_SLOT.locked()
