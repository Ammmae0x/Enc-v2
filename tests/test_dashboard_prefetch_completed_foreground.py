"""Completed standalone telemetry must not hide an active prefetch."""
from types import SimpleNamespace

from bot.web import api, progress


def test_completed_foreground_does_not_mask_active_prefetch(monkeypatch):
    monkeypatch.setattr(progress.conf, "WEB_DASHBOARD_ENABLED", True)
    monkeypatch.setattr(progress, "_samples", {})
    monkeypatch.setattr(api.job_control, "active", None)
    monkeypatch.setattr(api, "get_all_active_encoders", lambda: ())
    progress.transfer("download", "finished", 100, 100)
    progress.transfer("prefetch", "next", 25, 100)
    download = api.overview()["stages"]["download"]
    assert download["transfer_kind"] == "prefetch"
    assert download["current_bytes"] == 25
    assert download["total_bytes"] == 100


def test_unfinished_standalone_download_retains_priority(monkeypatch):
    monkeypatch.setattr(progress.conf, "WEB_DASHBOARD_ENABLED", True)
    monkeypatch.setattr(progress, "_samples", {})
    monkeypatch.setattr(api.job_control, "active", None)
    monkeypatch.setattr(api, "get_all_active_encoders", lambda: ())
    progress.transfer("download", "running", 40, 100)
    progress.transfer("prefetch", "next", 25, 100)
    download = api.overview()["stages"]["download"]
    assert download["transfer_kind"] == "foreground"
    assert download["current_bytes"] == 40


def test_active_job_owns_completed_download_and_idle_completion_stays_visible(monkeypatch):
    monkeypatch.setattr(progress.conf, "WEB_DASHBOARD_ENABLED", True)
    monkeypatch.setattr(progress, "_samples", {})
    monkeypatch.setattr(api, "get_all_active_encoders", lambda: ())
    slot = progress.TransferSlot()
    progress.transfer("download", "finished", 100, 100, slot=slot)
    monkeypatch.setattr(api.job_control, "active", None)
    assert api.overview()["stages"]["download"]["progress"] == 100
    progress.transfer("prefetch", "next", 25, 100)
    monkeypatch.setattr(api.job_control, "active", SimpleNamespace(
        stage="download", job=SimpleNamespace(download=SimpleNamespace(dashboard_progress=slot), sdt=None, queue_id=(1, 2)),
    ))
    assert api.overview()["stages"]["download"]["transfer_kind"] == "foreground"
