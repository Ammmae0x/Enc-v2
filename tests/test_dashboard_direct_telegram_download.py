"""Raw Telegram media downloads should publish the same owner-scoped progress."""
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from bot.web import progress
from bot.workers.downloaders import download


@pytest.mark.parametrize("as_file_id", [False, True])
async def test_raw_telegram_target_publishes_progress_and_keeps_reused_owner(tmp_path, monkeypatch, as_file_id):
    monkeypatch.setattr(progress.conf, "WEB_DASHBOARD_ENABLED", True)
    monkeypatch.setattr(progress, "_samples", {})
    monkeypatch.setattr(download, "get_aria2", lambda: None)
    monkeypatch.setattr(download, "code", Mock())
    monkeypatch.setattr(download, "decode", Mock())
    dl = download.Downloader(_id="raw-progress", folder=str(tmp_path))
    monkeypatch.setattr(dl, "get_dl_info", AsyncMock())
    monkeypatch.setattr(dl, "log_download", AsyncMock())
    monkeypatch.setattr(dl, "wait", AsyncMock())
    previous_callback = None
    target_id = "BAACAgIAAxkBAAIBZ123456789"
    target = target_id if as_file_id else SimpleNamespace(file_id=target_id)

    async def fake_download(message, file_name, progress=None, progress_args=()):
        nonlocal previous_callback
        assert message is target
        assert progress is not None, "Direct file/file-ID transfers must report progress"
        await progress(3, 10, *progress_args)
        sample = dl.dashboard_progress
        assert _current()["current_bytes"] == 3
        assert _current()["total_bytes"] == 10
        if previous_callback is not None:
            callback, args = previous_callback
            await callback(9, 10, *args)
            assert _current()["current_bytes"] == 3, "Closed predecessor must not overwrite the successor"
            assert dl.dashboard_progress is sample
        previous_callback = progress, progress_args
        Path(file_name).write_bytes(b"synthetic!")
        await progress(10, 10, *progress_args)
        return file_name

    def _current():
        return progress.latest("download")

    monkeypatch.setattr(download.pyro, "download_media", fake_download)
    assert await dl.start("first.mkv", target, message=None, e=None)
    assert dl.dashboard_progress.closed
    assert await dl.start("second.mkv", target, message=None, e=None)
