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
    assert progress.latest("download")["speed"] == "2.00 MiB/s"
