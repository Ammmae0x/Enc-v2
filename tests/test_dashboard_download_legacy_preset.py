"""Opaque restored metadata must not hide a live download from Overview."""

from types import SimpleNamespace

import pytest

from bot.config import _bot
from bot.web import api, progress


@pytest.mark.parametrize("metadata,expected", [
    ("legacy", None),
    (["old", "state"], None),
    (42, None),
    (None, None),
    ({"preset": "balanced"}, "balanced"),
    ({"preset": ["bad"]}, None),
    ({"preset": 42}, None),
    ({}, None),
])
def test_active_download_preset_handles_legacy_metadata(monkeypatch, metadata, expected):
    qid = (7, 1)
    queue_meta = {qid: metadata}
    monkeypatch.setattr(_bot, "queue_meta", queue_meta)
    monkeypatch.setattr(api, "get_all_active_encoders", lambda: ())
    monkeypatch.setattr(api.job_control, "active", SimpleNamespace(
        stage="download",
        job=SimpleNamespace(download=True, sdt=None, queue_id=qid),
    ))
    monkeypatch.setattr(progress.conf, "WEB_DASHBOARD_ENABLED", True)
    monkeypatch.setattr(progress, "_samples", {})
    progress.transfer("download", "neutral.mp4", 25, 100)
    view = api.overview()
    assert view["active_job"]["stage"] == "download"
    assert view["active_job"]["progress_pct"] == 25
    assert view["active_job"]["preset"] == expected
    assert view["stages"]["download"]["current_bytes"] == 25
    assert _bot.queue_meta is queue_meta and queue_meta[qid] is metadata
