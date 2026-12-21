"""Transfer samples expire by elapsed time, not an adjusted system clock."""
from types import SimpleNamespace

from bot.web import progress


def test_progress_expiry_is_independent_of_wall_clock_changes(monkeypatch):
    monkeypatch.setattr(progress.conf, "WEB_DASHBOARD_ENABLED", True)
    monkeypatch.setattr(progress, "_samples", {})
    wall, elapsed = [1000.0], [50.0]
    monkeypatch.setattr(
        progress, "time", SimpleNamespace(time=lambda: wall[0], monotonic=lambda: elapsed[0])
    )

    progress.transfer("upload", "movie.mkv", 50, 100, speed=10)
    wall[0] += 3600
    elapsed[0] += 30
    assert progress.latest("upload")["progress"] == 50
    wall[0] -= 7200
    elapsed[0] += 16
    assert progress.latest("upload") is None

    progress.transfer("upload", "movie.mkv", 100, 100, speed=10)
    wall[0] -= 3600
    elapsed[0] += 3
    assert progress.latest("upload") is None
