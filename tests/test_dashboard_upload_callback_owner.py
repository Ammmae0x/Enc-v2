"""Telegram callbacks must not publish through a subsequently renewed upload slot."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from bot.config import _bot
from bot.web import progress
from bot.workers.uploaders import upload


@pytest.mark.parametrize("video", [False, True])
async def test_reused_uploader_ignores_previous_transfer_callback(tmp_path, monkeypatch, video):
    monkeypatch.setattr(progress.conf, "WEB_DASHBOARD_ENABLED", True)
    monkeypatch.setattr(progress, "_samples", {})
    monkeypatch.setattr(upload, "code", Mock())
    monkeypatch.setattr(upload, "decode", Mock())
    monkeypatch.setattr(upload, "_resolve_upload_thumb", AsyncMock(return_value=None))
    monkeypatch.setattr(upload, "get_video_metadata", AsyncMock(return_value=(10, 640, 360)))
    monkeypatch.setattr(_bot, "hd_video_cover", False)
    worker = upload.Uploader(_id="reused")
    worker.force_up_as_files = not video
    previous = None
    first = tmp_path / "first.mkv"
    second = tmp_path / "second.mkv"
    first.write_bytes(b"synthetic!")
    second.write_bytes(b"synthetic!")

    async def send(progress=None, progress_args=(), **kwargs):
        nonlocal previous
        await progress(3, 10, *progress_args)
        if previous:
            callback, args = previous
            await callback(9, 10, *args)
            assert latest()["current_bytes"] == 3, "Previous upload must not overwrite a new upload's progress"
            assert latest().get("category") is None
        previous = progress, progress_args
        await progress(10, 10, *progress_args)
        return SimpleNamespace(id=1)

    def latest():
        return progress.latest("upload")

    message = SimpleNamespace(reply_document=send, reply_video=send)
    worker.content_category = "nsfw"
    assert await worker.start(1, str(first), None, None, "", message, force_video=video, has_spoiler=False)
    assert worker.dashboard_progress.closed
    worker.content_category = None
    assert await worker.start(1, str(second), None, None, "", message, force_video=video, has_spoiler=False)
