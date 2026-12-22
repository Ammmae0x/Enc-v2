"""Memory headroom must obey a finite parent cgroup, including sibling use."""
from types import SimpleNamespace

from bot.utils import nsfw_visual, telemetry

MIB = 1024 ** 2
ROOT = "/sys/fs/cgroup"
PARENT = ROOT + "/tenant"
LEAF = PARENT + "/worker"


def _nested_memory(monkeypatch, leaf_limit, parent_current, parent_limit=1024):
    monkeypatch.setattr(telemetry.psutil, "virtual_memory", lambda: SimpleNamespace(
        total=64 * 1024 * MIB, used=1024 * MIB, available=32 * 1024 * MIB, percent=2,
    ))
    monkeypatch.setattr(telemetry, "_resolve_self_cgroup_dirs", lambda *_args: (LEAF, "/missing"))
    values = {
        LEAF + "/memory.current": str(128 * MIB),
        LEAF + "/memory.max": leaf_limit,
        PARENT + "/memory.current": str(parent_current * MIB),
        PARENT + "/memory.max": str(parent_limit * MIB),
        ROOT + "/memory.current": str(1000 * MIB),
        ROOT + "/memory.max": "max",
    }
    monkeypatch.setattr(telemetry, "_read_first_line", values.get)
    monkeypatch.setattr(telemetry, "_read_cgroup_stat_value", lambda path, key:
            32 * MIB if path == PARENT + "/memory.stat" else 0)


def test_unlimited_leaf_inherits_real_parent_headroom(monkeypatch):
    _nested_memory(monkeypatch, "max", 900)
    ordinary = telemetry.read_container_memory()
    strict = telemetry.read_container_memory(require_explicit_limit=True)
    assert ordinary["limit_bytes"] == 1024 * MIB
    assert ordinary["free_bytes"] == (1024 - 900 + 32) * MIB
    assert strict["source"] == "cgroup_v2"
    assert strict["free_bytes"] == (1024 - 900) * MIB
    # Both normal visual inference and the larger retry must respect the
    # actual inherited allowance instead of the unrestricted host memory.
    assert not nsfw_visual._headroom(512)
    assert not nsfw_visual._retry_headroom(640)


def test_finite_leaf_cannot_ignore_parent_sibling_memory_pressure(monkeypatch):
    _nested_memory(monkeypatch, str(512 * MIB), 950)
    assert telemetry.read_container_memory()["free_bytes"] == (1024 - 950 + 32) * MIB
    strict = telemetry.read_container_memory(require_explicit_limit=True)
    assert strict["free_bytes"] == (1024 - 950) * MIB


def test_smaller_leaf_remains_bottleneck_if_parent_has_room(monkeypatch):
    _nested_memory(monkeypatch, str(256 * MIB), 300)
    ordinary = telemetry.read_container_memory()
    assert ordinary["limit_bytes"] == 256 * MIB
    assert ordinary["used_bytes"] == 128 * MIB
    assert ordinary["free_bytes"] == 128 * MIB


def test_parent_pressure_does_not_raise_ffmpeg_allocation_ceiling(monkeypatch):
    from bot.workers.encoders.encode import apply_cgroup_tune

    # The 2 GiB parent has the tightest headroom, but the worker can never
    # allocate more than its smaller 512 MiB leaf limit, even if siblings exit.
    _nested_memory(monkeypatch, str(512 * MIB), 2000, parent_limit=2048)
    memory = telemetry.read_container_memory()
    assert memory["free_bytes"] == 80 * MIB
    cmd = ["ffmpeg", "-i", "input.mkv", "-c:v", "libx265", "output.mkv"]
    tuned, _ = apply_cgroup_tune(cmd, src_height=1080, cgroup_vcpus=8.0)
    assert tuned[tuned.index("-threads") + 1] == "2"
    assert "pools=1" in tuned[tuned.index("-x265-params") + 1]
    assert memory["effective_limit_bytes"] == 512 * MIB


async def test_percentage_admission_guards_respect_busy_ancestor(monkeypatch, tmp_path):
    from unittest.mock import AsyncMock
    from bot.config import _bot
    from bot.utils import quality_utils
    from bot.workers.downloaders import dl_helpers
    from bot.workers.encoders import encode

    # The leaf has less free bytes but only 50% pressure. The larger parent
    # has a little more free memory while already above the configured 80%.
    _nested_memory(monkeypatch, str(256 * MIB), 1888, parent_limit=2048)
    memory = telemetry.read_container_memory()
    assert memory["free_bytes"] == 128 * MIB and memory["pct"] == 50
    assert memory["pressure_pct"] == 90.6
    monkeypatch.setattr(_bot, "prefetch_max_ram_pct", 80)
    monkeypatch.setattr(encode, "get_all_active_encoders", lambda: [1])
    current = iter([True, False])
    sleep = AsyncMock()
    with monkeypatch.context() as patch:
        patch.setattr(dl_helpers.asyncio, "sleep", sleep)
        assert not await dl_helpers._wait_prefetch_memory(lambda: next(current, False))
        sleep.assert_awaited_once_with(5)

    src = tmp_path / "source.mkv"
    out = tmp_path / "output.mkv"
    src.write_bytes(b"source")
    out.write_bytes(b"output")
    execute = AsyncMock()
    cmd = ["ffmpeg", "-i", str(src), "-c:v", "libx265", "-crf", "26", str(out)]
    result = await quality_utils.min_ssim_guard(
        str(src), str(out), 65, {"ssim": 0.8},
        {"quality_guard_enabled": True, "prefetch_max_ram_pct": 80}, cmd, execute,
    )
    assert result["reason"] == "high_ram"
    execute.assert_not_awaited()
