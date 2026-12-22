"""Dashboard speed is based on transfer time, not a wall-clock adjustment."""
from types import SimpleNamespace

import pytest

from bot.web import progress

MIB = 1024 * 1024


@pytest.mark.parametrize("start", [None, 998.0])
@pytest.mark.parametrize("wall_shift", [-3600, 3600])
def test_dashboard_transfer_speed_uses_elapsed_time(monkeypatch, start, wall_shift):
    monkeypatch.setattr(progress.conf, "WEB_DASHBOARD_ENABLED", True)
    monkeypatch.setattr(progress, "_samples", {})
    wall, elapsed = [1000.0], [50.0]
    monkeypatch.setattr(
        progress, "time", SimpleNamespace(time=lambda: wall[0], monotonic=lambda: elapsed[0])
    )
    progress.transfer("download", "one/Intro.mkv", MIB, 16 * MIB, start=start)
    wall[0] += wall_shift
    elapsed[0] += 2
    progress.transfer("download", "one/Intro.mkv", (8 if start else 4) * MIB, 16 * MIB, start=start)
    assert progress.latest("download")["speed"] == ("2.00 MiB/s" if start else "1.50 MiB/s")


def test_prefetch_speed_and_eta_measure_bytes_since_first_callback(monkeypatch):
    monkeypatch.setattr(progress.conf, "WEB_DASHBOARD_ENABLED", True)
    monkeypatch.setattr(progress, "_samples", {})
    clock = [100.0]
    monkeypatch.setattr(progress, "time", SimpleNamespace(time=lambda: clock[0], monotonic=lambda: clock[0]))
    slot = progress.TransferSlot()
    progress.transfer("prefetch", "clip.part", 100 * MIB, 200 * MIB, slot=slot)
    assert progress.latest("prefetch", slot=slot)["speed"] is None
    clock[0] += 2
    progress.transfer("prefetch", "clip.part", 104 * MIB, 200 * MIB, slot=slot)
    row = progress.latest("prefetch", slot=slot)
    assert row["speed"] == "2.00 MiB/s"
    assert row["eta"] == 48
    assert row["current_bytes"] == 104 * MIB
    # A retry that rewinds the counter starts another measurement window.
    clock[0] += 1
    progress.transfer("prefetch", "clip.part", 20 * MIB, 200 * MIB, slot=slot)
    assert progress.latest("prefetch", slot=slot)["speed"] is None
    clock[0] += 2
    progress.transfer("prefetch", "clip.part", 20 * MIB, 200 * MIB, slot=slot)
    assert progress.latest("prefetch", slot=slot)["speed"] is None
    clock[0] += 2
    progress.transfer("prefetch", "clip.part", 24 * MIB, 200 * MIB, slot=slot)
    assert progress.latest("prefetch", slot=slot)["speed"] == "1.00 MiB/s"
    assert progress.latest("prefetch", slot=slot)["eta"] == 176
