import asyncio
import threading
from pathlib import Path

import pytest

from bot.utils import encode_ram_state
from bot.utils import encode_staging as shm


@pytest.fixture
def staging(tmp_path, monkeypatch):
    root = tmp_path / "tmpfs"
    root.mkdir()
    src = tmp_path / "test.mkv"
    src.write_bytes(b"input")
    monkeypatch.setattr(shm, "_ROOT", root)
    monkeypatch.setattr(encode_ram_state, "_cooldown_until", 0)
    monkeypatch.setattr(shm, "_tmpfs_available", lambda n: True)
    monkeypatch.setattr(shm.conf, "ENCODE_SHM_ENABLED", True)
    monkeypatch.setattr(shm.conf, "ENCODE_SHM_MAX_MB", 96)
    mem = {
        "source": "cgroup_v2",
        "explicit_limit": True,
        "limit_bytes": 1024**3,
        "available_bytes": 650 * shm.MIB,
        "pct": 35,
        "stat": {"anon": 10, "file": 15},
        "psi": {"some": {"avg10": 0}, "full": {"avg10": 0}},
    }
    monkeypatch.setattr(shm.telemetry, "read_container_memory", lambda **kw: mem)
    return root, src, mem


@pytest.mark.parametrize(
    "condition",
    [
        "disabled",
        "unavailable",
        "tight",
        "pressure",
        "large",
        "symlink",
        "after",
        "denied",
    ],
)
async def test_reject(staging, monkeypatch, condition):
    root, src, mem = staging
    if condition == "disabled":
        monkeypatch.setattr(shm.conf, "ENCODE_SHM_ENABLED", False)
    if condition == "large":
        monkeypatch.setattr(shm.conf, "ENCODE_SHM_MAX_MB", 0)
    if condition == "tight":
        mem["available_bytes"] = 383 * shm.MIB
    if condition == "pressure":
        mem["psi"]["some"]["avg10"] = 1
    if condition == "unavailable":
        monkeypatch.setattr(shm, "_tmpfs_available", lambda n: False)
    if condition == "symlink":
        link = src.with_suffix(".link")
        link.symlink_to(src)
        src = link
    if condition == "after":
        readings = iter([mem, dict(mem, pct=80)])
        monkeypatch.setattr(
            shm.telemetry, "read_container_memory", lambda **kw: next(readings)
        )
    if condition == "denied":

        def denied(*args, **kwargs):
            raise PermissionError

        monkeypatch.setattr(shm.tempfile, "mkdtemp", denied)
    async with shm.maybe_stage_input_to_shm(src, "job") as result:
        assert result == src
        assert not list(root.iterdir())
    assert src.exists()


async def test_error_cleanup_and_ownership(staging):
    root, src, _ = staging
    with pytest.raises(RuntimeError):
        async with shm.maybe_stage_input_to_shm(src, "../../bad") as result:
            assert Path(result).read_bytes() == src.read_bytes()
            assert Path(result).parent.parent == root
            async with shm.maybe_stage_input_to_shm(src, "nested") as nested:
                assert nested == src
            raise RuntimeError
    assert not list(root.iterdir())
    assert src.exists()


async def test_cancel_during_copy(staging, monkeypatch):
    root, src, _ = staging
    start = threading.Event()
    proceed = threading.Event()
    original = shm._stage

    def delay(*args):
        result = original(*args)
        start.set()
        proceed.wait(5)
        return result

    monkeypatch.setattr(shm, "_stage", delay)

    async def stage():
        async with shm.maybe_stage_input_to_shm(src, "job"):
            pytest.fail("cancelled before entry")

    task = asyncio.create_task(stage())
    assert await asyncio.to_thread(start.wait, 3)
    task.cancel()
    proceed.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not list(root.iterdir()) and not shm._reserved


def test_startup_sweep(staging):
    root, src, _ = staging
    stale = root / "encv2_12_abcdefgh"
    stale.mkdir(mode=0o700)
    (stale / "partial").touch()
    other = root / "encv2_foreign"
    other.mkdir()
    link = root / "encv2_13_abcdefgh"
    link.symlink_to(src.parent, target_is_directory=True)
    shm.sweep_staging()
    assert not stale.exists()
    assert link.is_symlink() and src.exists() and other.exists()


@pytest.mark.parametrize("failure", ["pressure", "headroom", "unavailable", "oom_cooldown"])
async def test_staging_aborts_before_copying_rest_when_headroom_changes(staging, monkeypatch, failure):
    root, src, mem = staging
    size = 48 * shm.MIB
    with src.open("wb") as stream:
        stream.truncate(size)
    written = []

    def sample(**kwargs):
        assert kwargs["require_explicit_limit"] is True
        candidates = list(root.glob("*/input.mkv"))
        written.append(candidates[0].stat().st_size if candidates else 0)
        if len(written) == 1:
            return mem
        if failure == "pressure":
            return dict(mem, pct=80)
        if failure == "headroom":
            return dict(mem, available_bytes=490 * shm.MIB)
        if failure == "oom_cooldown":
            encode_ram_state.record_oom()
            return mem
        return {"source": "unknown"}

    monkeypatch.setattr(shm.telemetry, "read_container_memory", sample)
    async with shm.maybe_stage_input_to_shm(src, "job", minimum=480 * shm.MIB) as result:
        assert result == src
        assert not list(root.iterdir())
    assert 0 < written[1] <= 8 * shm.MIB, written
    assert src.stat().st_size == size
    assert not shm._reserved


async def test_staging_does_not_start_when_copy_would_consume_launch_reserve(staging, monkeypatch):
    root, src, mem = staging
    with src.open("wb") as stream:
        stream.truncate(48 * shm.MIB)
    mem["available_bytes"] = 500 * shm.MIB
    # Meets legacy 3.5x/256-MiB staging budget, but cannot preserve the
    # requested 480-MiB launch reserve after copying the full 48-MiB source.
    calls = []
    original = shm.tempfile.mkdtemp

    def tracked(*args, **kwargs):
        calls.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(shm.tempfile, "mkdtemp", tracked)
    async with shm.maybe_stage_input_to_shm(src, "job", minimum=480 * shm.MIB) as result:
        assert result == src
    assert calls == []
    assert not list(root.iterdir())


async def test_healthy_staged_copy_preserves_file_contents(staging, monkeypatch):
    root, src, mem = staging
    data = b"neutral synthetic local input\n" * 650_000
    src.write_bytes(data)
    samples = []

    def sample(**_):
        samples.append(1)
        return mem

    monkeypatch.setattr(shm.telemetry, "read_container_memory", sample)
    async with shm.maybe_stage_input_to_shm(src, "job", minimum=480 * shm.MIB) as result:
        assert Path(result) != src
        assert Path(result).read_bytes() == data
    assert src.read_bytes() == data
    assert not list(root.iterdir())
    assert len(samples) >= 4  # Initial, two periodic checks, and final.
