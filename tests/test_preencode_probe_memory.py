"""Optional encode probes must not begin when a small container is saturated."""
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from bot.config import _bot
from bot.utils import media_sampling, target_size, telemetry

MIB = 1024**2


@pytest.mark.parametrize("available", [80, 180])
async def test_crf_slice_refuses_low_memory(tmp_path, monkeypatch, available):
    source = tmp_path / "input.mkv"
    source.touch()
    monkeypatch.setattr(_bot, "sampling_min_free_ram_mb", 128, raising=False)
    monkeypatch.setattr(telemetry, "read_container_memory", lambda: {
        "effective_limit_bytes": 1024 * MIB, "available_bytes": available * MIB,
    })
    monkeypatch.setattr(telemetry, "read_container_vcpus", lambda: 2.0)
    runner = AsyncMock(return_value=(0, "", ""))
    monkeypatch.setattr(target_size, "run_subprocess_exec", runner)
    with pytest.raises(RuntimeError, match="headroom"):
        await target_size._run_probe_slices(
            str(source), ["-c:v", "libx264"], "-crf", [(0, 1)], 28, str(tmp_path), "test",
        )
    runner.assert_not_awaited()
    assert list(tmp_path.iterdir()) == [source]


async def test_crf_slice_rechecks_between_samples(tmp_path, monkeypatch):
    source = tmp_path / "input.mkv"
    source.touch()
    available = 400
    monkeypatch.setattr(_bot, "sampling_min_free_ram_mb", 128, raising=False)
    monkeypatch.setattr(telemetry, "read_container_memory", lambda: {
        "effective_limit_bytes": 1024 * MIB, "available_bytes": available * MIB,
    })
    monkeypatch.setattr(telemetry, "read_container_vcpus", lambda: 2.0)
    async def fake_run(argv, **kwargs):
        nonlocal available
        Path(argv[-1]).write_bytes(b"sample")
        available = 160
        return 0, "", ""
    runner = AsyncMock(side_effect=fake_run)
    monkeypatch.setattr(target_size, "run_subprocess_exec", runner)
    with pytest.raises(RuntimeError, match="headroom"):
        await target_size._run_probe_slices(
            str(source), ["-c:v", "libx264"], "-crf", [(0, 1), (1, 1)], 28, str(tmp_path), "test",
        )
    assert runner.await_count == 1
    assert list(tmp_path.iterdir()) == [source]


async def test_sample_encode_refuses_low_memory(tmp_path, monkeypatch):
    monkeypatch.setattr(_bot, "sampling_min_free_ram_mb", 128, raising=False)
    monkeypatch.setattr(media_sampling, "read_container_memory", lambda: {
        "effective_limit_bytes": 1024 * MIB, "available_bytes": 180 * MIB,
    })
    runner = AsyncMock(side_effect=AssertionError("unsafe launch"))
    monkeypatch.setattr(media_sampling.asyncio, "create_subprocess_exec", runner)
    with pytest.raises(RuntimeError, match="headroom"):
        await media_sampling.sample(
            ["ffmpeg", "-i", "input.mkv", "-c:v", "libx264", "output.mkv"],
            "output.mkv", tmp_path / "sample.mkv", 0, 1,
        )
    runner.assert_not_awaited()


@pytest.mark.parametrize(
    "memory,minimum_mb,rejected",
    [
        ({"effective_limit_bytes": 1024 * MIB, "available_bytes": 256 * MIB}, 128, False),
        ({"limit_bytes": 2 * 1024 * MIB, "available_bytes": 180 * MIB}, 128, False),
        ({"limit_bytes": 1024 * MIB, "free_bytes": 300 * MIB}, 384, True),
        ({"limit_bytes": 1024 * MIB, "available_bytes": 0}, 128, True),
        ({"limit_bytes": 1024 * MIB}, 128, False),
    ],
)
def test_probe_memory_floor(memory, minimum_mb, rejected):
    if rejected:
        with pytest.raises(RuntimeError, match="headroom"):
            telemetry.require_encode_probe_headroom(memory, minimum_mb)
    else:
        telemetry.require_encode_probe_headroom(memory, minimum_mb)
