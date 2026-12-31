"""A temporary media process must release its allocation on observed pressure."""
import asyncio
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from bot.config import _bot
from bot.utils import media_sampling, target_size, telemetry

MIB = 1024**2


@pytest.mark.asyncio
async def test_crf_probe_aborts_mid_sample(tmp_path, monkeypatch):
    source = tmp_path / "input.mkv"
    source.touch()
    available = 400
    cleaned = False
    finished = False
    monkeypatch.setattr(_bot, "sampling_min_free_ram_mb", 128, raising=False)
    monkeypatch.setattr(telemetry, "read_container_memory", lambda **_: {
        "effective_limit_bytes": 1024 * MIB, "available_bytes": available * MIB,
    })
    monkeypatch.setattr(telemetry, "read_container_vcpus", lambda: 2.0)

    async def run(argv, **kwargs):
        nonlocal available, cleaned, finished
        available = 64
        try:
            await asyncio.sleep(0.5)
            finished = True
            Path(argv[-1]).write_bytes(b"sample")
            return 0, "", ""
        finally:
            await asyncio.sleep(0.01)
            cleaned = True

    runner = AsyncMock(side_effect=run)
    monkeypatch.setattr(target_size, "run_subprocess_exec", runner)
    with pytest.raises(RuntimeError, match="headroom"):
        await target_size._run_probe_slices(
            str(source), ["-c:v", "libx264"], "-crf", [(0, 1), (1, 1)],
            28, str(tmp_path), "synthetic",
        )
    assert cleaned and not finished and runner.await_count == 1
    assert list(tmp_path.iterdir()) == [source]


@pytest.mark.asyncio
@pytest.mark.parametrize("required", [False, True])
async def test_optional_sampler_reaps_before_unlocking(monkeypatch, required):
    available = 400
    killed = False
    cleaned = False
    slot = asyncio.Semaphore(1)
    monkeypatch.setattr(media_sampling, "_SLOT", slot)
    monkeypatch.setattr(media_sampling, "read_container_memory", lambda **_: {
        "effective_limit_bytes": 1024 * MIB, "available_bytes": available * MIB,
    })

    class Process:
        returncode = None

        @property
        def stdout(self):
            return self

        async def read(self, _):
            nonlocal available
            available = 64
            await asyncio.sleep(0.5)
            return b""

        async def wait(self):
            self.returncode = 0
            return 0

        def kill(self):
            nonlocal killed
            killed = True

        async def communicate(self):
            nonlocal cleaned
            assert slot.locked()
            await asyncio.sleep(0.01)
            self.returncode = -9
            cleaned = True
            return b"", b""

    monkeypatch.setattr(media_sampling.asyncio, "create_subprocess_exec", AsyncMock(return_value=Process()))
    if required:
        assert await media_sampling.run(required=True) == ""
        assert not killed
    else:
        with pytest.raises(RuntimeError, match="headroom"):
            await media_sampling.run()
        assert killed and cleaned
    assert not slot.locked()


@pytest.mark.asyncio
async def test_watch_repeated_cancel_waits_for_cleanup():
    from bot.utils.probe_memory import run_watched_probe

    started = asyncio.Event()
    cleaning = asyncio.Event()
    release = asyncio.Event()
    cleaned = asyncio.Event()
    memory = {"effective_limit_bytes": 1024 * MIB, "available_bytes": 400 * MIB}

    async def operation():
        started.set()
        try:
            await asyncio.Future()
        finally:
            cleaning.set()
            await release.wait()
            cleaned.set()

    task = asyncio.create_task(run_watched_probe(
        operation, memory=memory, read_memory=lambda **_: memory, stage="test",
    ))
    await started.wait()
    task.cancel()
    await cleaning.wait()
    task.cancel()
    await asyncio.sleep(0)
    assert not task.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert cleaned.is_set()


@pytest.mark.asyncio
async def test_large_or_unknown_budget_does_not_poll():
    from bot.utils.probe_memory import run_watched_probe

    def no_poll():
        raise AssertionError("not a small known limit")

    for memory in ({}, {"effective_limit_bytes": 2 * 1024 * MIB}):
        assert await run_watched_probe(
            AsyncMock(return_value="ok"), memory=memory, read_memory=no_poll, stage="test",
        ) == "ok"



def _explicit_av1_memory(available=800):
    return {"source": "cgroup_v2", "explicit_limit": True, "stat_complete": True,
            "effective_limit_bytes": 1024 * MIB, "available_bytes": available * MIB}


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["raw_pressure", "unknown_limit", "incomplete_stat", "read_error"])
async def test_small_av1_poll_uses_raw_headroom_and_fails_closed(monkeypatch, failure):
    from bot.utils import probe_memory

    reads, cleaned = [], []
    monkeypatch.setattr(probe_memory, "_POLL_SECONDS", 0.001)

    def read(**kwargs):
        reads.append(kwargs)
        if not kwargs.get("require_explicit_limit"):
            return _explicit_av1_memory(284)  # adjusted working set credits cache
        if failure == "raw_pressure":
            return _explicit_av1_memory(84)
        if failure == "unknown_limit":
            return {"source": "host", "available_bytes": 4 * 1024 * MIB}
        if failure == "incomplete_stat":
            return dict(_explicit_av1_memory(), stat_complete=False)
        raise OSError("controlled telemetry error")

    async def operation():
        try:
            await asyncio.Event().wait()
        finally:
            cleaned.append(True)

    with pytest.raises(probe_memory.ProbeHeadroomError,match="headroom"):
        await asyncio.wait_for(probe_memory.run_watched_probe(
            operation,memory=_explicit_av1_memory(),read_memory=read,
            stage="controlled-av1",strict_av1_cgroup=True),timeout=2.0)
    assert cleaned == [True]
    assert reads == [{"require_explicit_limit":True,"cache_ttl_s":0.0}]


@pytest.mark.asyncio
async def test_strict_av1_unknown_initial_snapshot_never_launches():
    from bot.utils import probe_memory

    op = AsyncMock()
    with pytest.raises(probe_memory.ProbeHeadroomError,match="before"):
        await probe_memory.run_watched_probe(op,memory={"source":"host"},
            read_memory=lambda **_: {},stage="controlled-av1",strict_av1_cgroup=True)
    op.assert_not_awaited()


@pytest.mark.asyncio
async def test_non_av1_watcher_uses_uncached_general_read(monkeypatch):
    from bot.utils import probe_memory

    monkeypatch.setattr(probe_memory,"_POLL_SECONDS",0.001)
    reads = []
    def general(**kwargs):
        reads.append(kwargs)
        return _explicit_av1_memory(64)
    async def operation():
        await asyncio.Event().wait()
    with pytest.raises(probe_memory.ProbeHeadroomError,match="Insufficient"):
        await asyncio.wait_for(probe_memory.run_watched_probe(
            operation,memory=_explicit_av1_memory(),read_memory=general,
            stage="controlled-legacy"),timeout=2.0)
    assert reads == [{"cache_ttl_s": 0.0}]


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["adaptive", "validation"])
async def test_optional_av1_preview_and_witness_poll_raw_memory(monkeypatch, route):
    from bot.utils import probe_memory
    from bot.utils.av1_adaptive_preview import _run_bounded
    from bot.utils.av1_probe_admission import validate_av1_probe_output

    reads, cleaned = [], []
    monkeypatch.setattr(probe_memory, "_POLL_SECONDS", 0.001)
    def read(**kwargs):
        reads.append(kwargs)
        # Initial explicit admission passes. Only raw polling exposes pressure.
        if kwargs.get("require_explicit_limit"):
            return _explicit_av1_memory(800 if len(reads)==1 else 84)
        return _explicit_av1_memory(284)
    monkeypatch.setattr(telemetry, "read_container_memory", read)
    async def runner(*args, **kwargs):
        try:
            await asyncio.Event().wait()
        finally:
            cleaned.append(True)
    if route=="adaptive":
        work=_run_bounded(["ffprobe","-v","error"],runner,floor=320)
    else:
        work=validate_av1_probe_output("sample.mkv",runner)
    with pytest.raises(probe_memory.ProbeHeadroomError,match="Insufficient headroom"):
        await asyncio.wait_for(work,timeout=2.0)
    assert cleaned==[True]
    assert reads==[{"require_explicit_limit":True,"cache_ttl_s":0.0}]*2
