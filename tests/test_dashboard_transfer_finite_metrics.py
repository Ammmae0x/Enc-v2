"""Malformed torrent/direct-link telemetry never interrupts the download callback."""
from types import SimpleNamespace

import pytest

from bot.web import progress


@pytest.mark.parametrize("speed", [float("nan"), float("inf"), -1, "unknown", True, 0])
def test_unknown_transfer_speed_keeps_bytes_and_progress(monkeypatch, speed):
    monkeypatch.setattr(progress.conf, "WEB_DASHBOARD_ENABLED", True)
    monkeypatch.setattr(progress, "_samples", {})
    progress.transfer("download", "clip", 100, 200, speed=speed)
    row = progress.latest("download")
    assert row["current_bytes"] == 100
    assert row["total_bytes"] == 200
    assert row["progress"] == 50
    assert row["speed"] is None
    assert row["eta"] is None


def test_numeric_strings_and_invalid_wall_clock_hint(monkeypatch):
    monkeypatch.setattr(progress.conf, "WEB_DASHBOARD_ENABLED", True)
    monkeypatch.setattr(progress, "_samples", {})
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(progress, "time", SimpleNamespace(time=lambda: clock.now, monotonic=lambda: clock.now))
    progress.transfer("download", "clip", 1048576, 3145728, speed="1048576", start="bad")
    row = progress.latest("download")
    assert row["speed"] == "1.00 MiB/s"
    assert row["eta"] == 2
    progress.transfer("download", "other", 10, 20, start=float("nan"))
    assert progress.latest("download")["speed"] is None
    clock.now += 1
    progress.transfer("download", "other", 15, 20, start=float("nan"))
    assert progress.latest("download")["eta"] == 0


def test_extreme_estimates_do_not_overflow(monkeypatch):
    monkeypatch.setattr(progress.conf, "WEB_DASHBOARD_ENABLED", True)
    monkeypatch.setattr(progress, "_samples", {})
    progress.transfer("upload", "clip", 1, 10**400, speed=1e-300)
    row = progress.latest("upload")
    assert row["eta"] is None
    assert row["current_bytes"] == 1
