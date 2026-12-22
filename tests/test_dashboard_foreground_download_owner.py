"""A queued download cannot inherit another download's live progress."""

from types import SimpleNamespace

from bot.web import api, progress
from bot.workers.downloaders import download


async def test_active_download_does_not_show_previous_download_progress(monkeypatch):
    monkeypatch.setattr(progress.conf, "WEB_DASHBOARD_ENABLED", True)
    monkeypatch.setattr(progress, "_samples", {})
    monkeypatch.setattr(api, "get_all_active_encoders", lambda: ())
    monkeypatch.setattr(download, "get_aria2", lambda: None)
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(progress, "time", SimpleNamespace(
        time=lambda: clock.now, monotonic=lambda: clock.now,
    ))
    old, current = download.Downloader(), download.Downloader()
    old.file_name, current.file_name = "Previous.mkv", "Episode.mkv"

    await old.progress_for_pyrogram(90, 100, None, "", None, 99.0)
    clock.now += 1
    monkeypatch.setattr(api.job_control, "active", SimpleNamespace(
        stage="download",
        job=SimpleNamespace(download=current, sdt=None, queue_id=(7, 2)),
    ))
    waiting = api.overview()
    assert waiting["active_job"]["progress_pct"] is None
    assert waiting["active_job"]["display_name"] == "Episode.mkv"
    assert waiting["stages"]["download"] == {
        "transfer_kind": "foreground", "progress": None, "transfer_state": "waiting", "display_name": "Episode.mkv",
    }

    await current.progress_for_pyrogram(10, 100, None, "", None, 100.0)
    clock.now += 1
    await old.progress_for_pyrogram(99, 100, None, "", None, 99.0)
    view = api.overview()
    assert view["active_job"]["progress_pct"] == 10
    assert view["stages"]["download"]["progress"] == 10
    assert view["stages"]["download"]["display_name"] == "Episode.mkv"


async def test_foreground_progress_displays_only_its_known_filename(monkeypatch):
    monkeypatch.setattr(progress.conf, "WEB_DASHBOARD_ENABLED", True)
    monkeypatch.setattr(progress, "_samples", {})
    monkeypatch.setattr(download, "get_aria2", lambda: None)
    current = download.Downloader()
    current.file_name = "/private/downloads/Episode 12.mkv"
    await current.progress_for_pyrogram(10, 100, None, "", None, 99.0)
    assert progress.latest("download", slot=current.dashboard_progress)["display_name"] == "Episode 12.mkv"
    current.file_name = "https://example.invalid/path?token=private"
    await current.progress_for_pyrogram(10, 100, None, "", None, 99.0)
    assert "display_name" not in progress.latest("download", slot=current.dashboard_progress)

async def test_waiting_foreground_keeps_separate_prefetch_progress(monkeypatch):
    monkeypatch.setattr(progress.conf, "WEB_DASHBOARD_ENABLED", True)
    monkeypatch.setattr(progress, "_samples", {})
    monkeypatch.setattr(api, "get_all_active_encoders", lambda: ())
    monkeypatch.setattr(download, "get_aria2", lambda: None)
    current = download.Downloader()
    current.file_name = "Current.mkv"
    monkeypatch.setattr(api.job_control, "active", SimpleNamespace(
        stage="download", job=SimpleNamespace(download=current, sdt=None, queue_id=(7, 2)),
    ))
    progress.transfer("prefetch", "next.part", 20, 100, display_name="Next.mkv")
    view = api.overview()
    assert view["active_job"]["display_name"] == "Current.mkv"
    assert view["active_job"]["progress_pct"] is None
    assert view["stages"]["download"]["display_name"] == "Next.mkv"
    assert view["stages"]["download"]["progress"] == 20
