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
