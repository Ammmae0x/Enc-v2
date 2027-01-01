"""Regression tests: missing cgroup v2 PSI must not disable PRESSURE or x265/x264 deferral."""

from __future__ import annotations

from contextlib import asynccontextmanager

import pytest

from bot.utils import encode_ram_governor as ram
from bot.utils import telemetry
from bot.workers.auto import transcode_prep


def _no_psi_mem(*, used_pct: float, avail_mib: int, anon_mib: int, limit_bytes: int = 1_000_000_000):
    return {
        "source": "cgroup_v2",
        "explicit_limit": True,
        "stat_complete": True,
        "limit_bytes": limit_bytes,
        "effective_limit_bytes": limit_bytes,
        "available_bytes": avail_mib * ram.MIB,
        "pct": used_pct,
        "pressure_pct": used_pct,
        "stat": {
            "anon": anon_mib * ram.MIB,
            "file": 8 * ram.MIB,
            "shmem": 0,
        },
        "psi": None,
    }


def test_normalize_still_requires_psi_while_pressure_sample_fails_closed():
    low = _no_psi_mem(used_pct=20.0, avail_mib=760, anon_mib=180)
    assert ram.normalize(low) is None
    ps_low = ram.pressure_sample(low)
    assert ps_low is not None
    assert ps_low.psi_known is False
    assert ps_low.low is False
    assert ps_low.pressure is False

    # Incomplete stat must still return None
    assert ram.pressure_sample(dict(low, stat_complete=False)) is None
    # Malformed non-None psi must not silently fall back to zero PSI
    assert ram.pressure_sample(dict(low, psi={"some": "bad"})) is None

    high = _no_psi_mem(used_pct=90.1, avail_mib=94, anon_mib=844)
    assert ram.normalize(high) is None
    ps_high = ram.pressure_sample(high)
    assert ps_high is not None
    assert ps_high.pressure is True
    assert ps_high.low is False


@pytest.mark.asyncio
async def test_governor_enters_pressure_without_psi_and_never_enters_low_usage(monkeypatch):
    events = []

    @asynccontextmanager
    async def hold():
        events.append("pause")
        try:
            yield
        finally:
            events.append("resume")

    monkeypatch.setattr(telemetry, "reclaim_memory", lambda reason: events.append(reason))
    gov = ram.EncodeRamGovernor(1, ram.RuntimeHooks({}, hold, lambda *_: None, "", ""))

    await gov.tick(_no_psi_mem(used_pct=20.0, avail_mib=760, anon_mib=180))
    await gov.tick(_no_psi_mem(used_pct=20.0, avail_mib=760, anon_mib=180))
    assert gov.state == "MODERATE"
    assert events == []

    await gov.tick(_no_psi_mem(used_pct=90.1, avail_mib=94, anon_mib=844))
    assert gov.state == "PRESSURE"
    assert "pause" in events
    assert "mid_encode_pressure" in events
    assert gov.metrics["ram_pressure_events"] == 1

    await gov.release()
    assert events[-1] == "resume"


@pytest.mark.asyncio
async def test_software_encode_headroom_defers_x265_and_x264_without_psi(monkeypatch):
    tight = _no_psi_mem(used_pct=90.1, avail_mib=94, anon_mib=844)
    monkeypatch.setattr(telemetry, "read_container_memory", lambda: tight)
    with pytest.raises(transcode_prep.EncodeMemoryDeferred, match="libx265"):
        await transcode_prep._check_software_encode_headroom(
            ["ffmpeg", "-i", "in.mkv", "-c:v", "libx265", "out.mp4"]
        )

    tight_x264 = _no_psi_mem(used_pct=94.0, avail_mib=60, anon_mib=880)
    monkeypatch.setattr(telemetry, "read_container_memory", lambda: tight_x264)
    with pytest.raises(transcode_prep.EncodeMemoryDeferred, match="libx264"):
        await transcode_prep._check_software_encode_headroom(
            ["ffmpeg", "-i", "in.mkv", "-c:v", "libx264", "out.mp4"]
        )
