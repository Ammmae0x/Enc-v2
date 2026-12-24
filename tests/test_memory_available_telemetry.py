"""Availability aliases agree with the established memory headroom metrics."""
from types import SimpleNamespace

import pytest

from bot.utils import telemetry

MIB = 1024**2


@pytest.mark.parametrize("source", ["cgroup_v2", "cgroup_v1", "host"])
@pytest.mark.parametrize("strict", [False, True])
def test_available_memory_matches_existing_headroom(monkeypatch, tmp_path, source, strict):
    monkeypatch.setattr(telemetry.psutil, "virtual_memory", lambda: SimpleNamespace(
        total=8 * 1024 * MIB, used=1024 * MIB,
        available=4096 * MIB, percent=12.5,
    ))
    v1, v2 = tmp_path / "v1", tmp_path / "v2"
    v1.mkdir()
    v2.mkdir()
    if source == "cgroup_v2":
        (v2 / "memory.current").write_text(str(600 * MIB))
        (v2 / "memory.max").write_text(str(1024 * MIB))
        (v2 / "memory.stat").write_text(f"inactive_file {32*MIB}")
    if source == "cgroup_v1":
        (v1 / "memory.usage_in_bytes").write_text(str(600 * MIB))
        (v1 / "memory.limit_in_bytes").write_text(str(1024 * MIB))
        (v1 / "memory.stat").write_text(f"total_inactive_file {32*MIB}")
    result = telemetry.read_container_memory(
        cgroup_v1_dir=str(v1), cgroup_v2_dir=str(v2), require_explicit_limit=strict,
    )
    expected = 4096 if source == "host" else (424 if strict else 456)
    assert result["source"] == source
    assert result["free_bytes"] == result["available_bytes"] == expected * MIB
    assert result["available_mb"] == expected
