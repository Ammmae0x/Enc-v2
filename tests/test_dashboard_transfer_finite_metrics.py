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
    assert progress.latest("download")["eta"] == 1


def test_extreme_estimates_do_not_overflow(monkeypatch):
    monkeypatch.setattr(progress.conf, "WEB_DASHBOARD_ENABLED", True)
    monkeypatch.setattr(progress, "_samples", {})
    progress.transfer("upload", "clip", 1, 10**400, speed=1e-300)
    row = progress.latest("upload")
    assert row["eta"] is None
    assert row["current_bytes"] == 1


def test_optional_transfer_parts_are_display_only_and_owned(monkeypatch):
    monkeypatch.setattr(progress.conf, "WEB_DASHBOARD_ENABLED", True)
    monkeypatch.setattr(progress, "_samples", {})
    slot = progress.TransferSlot()
    progress.transfer("download", "fixture", 30, 100, slot=slot, fragment_index=2, fragment_count=5)
    row = progress.latest("download", slot=slot)
    assert (row["fragment_index"], row["fragment_count"]) == (2, 5)
    assert row["progress"] == 30
    for index, count in [(6, 5), (True, 5), (1.5, 5), (2, None), (0, 0), (1, 10**30)]:
        progress.transfer("download", "fixture", 40, 100, slot=slot, fragment_index=index, fragment_count=count)
        row = progress.latest("download", slot=slot)
        assert "fragment_index" not in row and "fragment_count" not in row
        assert row["progress"] == 40
    progress.transfer("download", "next", 0, None, slot=progress.TransferSlot())
    row = progress.latest("download")
    assert "fragment_index" not in row and "fragment_count" not in row
