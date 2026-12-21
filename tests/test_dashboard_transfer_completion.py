"""Only a genuinely complete transfer should disappear after two seconds."""
from types import SimpleNamespace

from bot.web import progress


def test_dashboard_keeps_almost_complete_transfer_until_it_really_finishes(monkeypatch):
    monkeypatch.setattr(progress.conf, "WEB_DASHBOARD_ENABLED", True)
    monkeypatch.setattr(progress, "_samples", {})
    clock = [100.0]
    monkeypatch.setattr(progress, "time", SimpleNamespace(time=lambda: clock[0], monotonic=lambda: clock[0]))

    progress.transfer("upload", "Movie.mkv", 9996, 10000, speed=8)
    assert progress.latest("upload")["progress"] == 99.9
    clock[0] += 3
    assert progress.latest("upload")["progress"] == 99.9

    progress.transfer("upload", "Movie.mkv", 10002, 10000, speed=8)
    assert progress.latest("upload")["progress"] == 100
    clock[0] += 3
    assert progress.latest("upload") is None
