"""Completed/cancelled transfer owners must not leave the dashboard falsely active."""
from unittest.mock import AsyncMock, Mock

import pytest

from bot.config import conf
from bot.web import progress
from bot.workers.downloaders import download
from bot.workers.uploaders import upload


@pytest.fixture
def telemetry(monkeypatch):
    monkeypatch.setattr(conf, "WEB_DASHBOARD_ENABLED", True)
    monkeypatch.setattr(progress, "_samples", {})


def test_terminal_download_clears_incomplete_sample(telemetry, monkeypatch):
    monkeypatch.setattr(download, "get_aria2", lambda: None)
    monkeypatch.setattr(download, "decode", Mock())
    downloader = download.Downloader(_id="terminal")
    progress.transfer("download", "clip.mkv", 1, 20, slot=downloader.dashboard_progress)
    assert progress.latest("download")["progress"] == 5
    downloader.is_cancelled = True
    downloader.un_register(force=True)
    assert progress.latest("download") is None


async def test_terminal_upload_clears_incomplete_nsfw_sample(telemetry, monkeypatch):
    monkeypatch.setattr(upload, "code", Mock())
    monkeypatch.setattr(upload, "decode", Mock())
    uploader = upload.Uploader(1, "terminal")
    uploader.content_category = "nsfw"

    async def failed(*args, **kwargs):
        await uploader.progress_for_pyrogram(1, 20, Mock(), "Uploading", None, 1,
                                             ["File: clip.mkv"])
        assert progress.latest("upload")["category"] == "nsfw"
        uploader.upload_error = "synthetic network failure"
        return None

    monkeypatch.setattr(uploader, "upload_video", failed)
    result = await uploader.start(1, "clip.mkv", None, None, "", None, force_video=True)
    assert result is None
    assert progress.latest("upload") is None


def test_terminal_owner_does_not_clear_newer_sample_or_republish_late_callback(telemetry):
    older, newer = progress.TransferSlot(), progress.TransferSlot()
    progress.transfer("upload", "same.mkv", 1, 20, slot=older, category="nsfw")
    progress.transfer("upload", "same.mkv", 8, 20, slot=newer)
    progress.finish_transfer("upload", older)
    assert progress.latest("upload")["current_bytes"] == 8
    assert progress.latest("upload").get("category") is None
    progress.transfer("upload", "same.mkv", 2, 20, slot=older, category="nsfw")
    assert progress.latest("upload")["current_bytes"] == 8
    progress.finish_transfer("upload", newer)
    assert progress.latest("upload") is None
    assert older.closed and newer.closed


def test_successful_complete_sample_keeps_existing_two_second_display(telemetry):
    slot = progress.TransferSlot()
    progress.transfer("download", "clip", 20, 20, slot=slot)
    progress.finish_transfer("download", slot, keep_complete=True)
    assert progress.latest("download")["progress"] == 100
    assert progress.latest("download", slot=slot) is None


async def test_cancelled_prefetch_ignores_late_callbacks_and_preserves_successor(telemetry, monkeypatch):
    from bot.config import _bot
    from bot.workers.downloaders import dl_helpers
    old, new = progress.TransferSlot(), progress.TransferSlot()
    previous, following = (1, 1), (1, 2)
    monkeypatch.setattr(dl_helpers, "_cache_progress_slot", old)
    monkeypatch.setattr(dl_helpers, "_cache_target_qid", previous)
    monkeypatch.setattr(dl_helpers, "_cache_task", None)
    monkeypatch.setattr(dl_helpers, "_cache_dl_path", None)
    monkeypatch.setattr(dl_helpers, "_cache_stage_path", None)
    monkeypatch.setattr(dl_helpers, "_cache_run_token", "old")
    monkeypatch.setattr(dl_helpers, "_self_cached_qid", None)
    monkeypatch.setattr(_bot, "cached", False)
    heartbeat = Mock()
    monkeypatch.setattr(dl_helpers, "record_download_heartbeat", heartbeat)
    await dl_helpers._prefetch_progress_cb(1, 20, previous, "old.part", old)
    assert progress.latest("prefetch")["current_bytes"] == 1
    dl_helpers.cancel_prefetch(target_qid=previous, preserve_ready=True)
    assert progress.latest("prefetch") is None
    await dl_helpers._prefetch_progress_cb(8, 20, following, "new.part", new)
    await dl_helpers._prefetch_progress_cb(2, 20, previous, "old.part", old)
    await dl_helpers.progress_for_pyrogram(3, 20, Mock(), "Downloading", None, 1,
                                            previous, "old.part", old)
    assert progress.latest("prefetch")["current_bytes"] == 8
    assert heartbeat.call_count == 2
    assert old.closed and not new.closed
