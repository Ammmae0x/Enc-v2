"""An unlimited cgroup row must not masquerade as real Railway memory headroom."""
from types import SimpleNamespace

import pytest

from bot.utils import nsfw_visual, telemetry

MIB = 1024**2


@pytest.mark.parametrize("version", [1, 2])
@pytest.mark.parametrize("finite", [False, True])
def test_cgroup_uses_host_available_and_verifies_railway_limit(monkeypatch, tmp_path, version, finite):
    monkeypatch.setattr(telemetry.psutil, "virtual_memory", lambda: SimpleNamespace(
        total=64 * 1024 * MIB, used=63 * 1024 * MIB, available=256 * MIB, percent=98.0,
    ))
    v1, v2 = tmp_path / "v1", tmp_path / "v2"
    v1.mkdir()
    v2.mkdir()
    if version == 2:
        (v2 / "memory.current").write_text(str(128 * MIB))
        (v2 / "memory.max").write_text(str(1024 * MIB) if finite else "max")
        (v2 / "memory.stat").write_text("inactive_file 0\n")
    else:
        (v1 / "memory.usage_in_bytes").write_text(str(128 * MIB))
        (v1 / "memory.limit_in_bytes").write_text(str(1024 * MIB if finite else 9223372036854771712))
        (v1 / "memory.stat").write_text("total_inactive_file 0\n")

    def read_memory(**kwargs):
        return telemetry.read_container_memory(
            cgroup_v1_dir=str(v1), cgroup_v2_dir=str(v2), **kwargs,
        )

    mem = read_memory()
    assert mem["source"] == f"cgroup_v{version}"
    assert mem["free_bytes"] == 256 * MIB
    assert mem["explicit_limit"] is finite
    monkeypatch.setattr(nsfw_visual, "read_container_memory", read_memory)
    monkeypatch.setenv("RAILWAY_SERVICE_ID", "synthetic")
    # Even with apparently sufficient host RAM, Railway must have a verified
    # finite container limit; do not infer it from an unlimited cgroup row.
    assert nsfw_visual._headroom(128) is finite
    assert not nsfw_visual._headroom(512)
    for key in ("RAILWAY_SERVICE_ID", "RAILWAY_ENVIRONMENT", "RAILWAY_ENVIRONMENT_ID"):
        monkeypatch.delenv(key, raising=False)
    assert nsfw_visual._headroom(128)
    assert not nsfw_visual._headroom(512)
