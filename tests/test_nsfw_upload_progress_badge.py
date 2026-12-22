"""Positive job classifications follow the delivery, not the next encoding job."""
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from pyrogram.enums import ParseMode
from pyrogram.parser import Parser

from bot.web import api, progress
from bot.workers.uploaders import coordinator, upload
from bot.workers.auto.pipeline import UploadJobContext, UploadPipelineManager


@pytest.mark.parametrize("category", ["nsfw", None, "anime"])
async def test_upload_progress_card_and_dashboard_transfer(category, monkeypatch):
    monkeypatch.setattr(progress.conf, "WEB_DASHBOARD_ENABLED", True)
    monkeypatch.setattr(progress, "_samples", {})
    monkeypatch.setattr(upload.tg_gate, "is_flooded", lambda: False)
    sent = AsyncMock()
    monkeypatch.setattr(upload, "edit_progress_message", sent)
    uploader = upload.Uploader(123, "test:1")
    uploader.content_category = category
    await uploader.progress_for_pyrogram(
        1024, 2048, Mock(), "Uploading", Mock(), time.time() - 1,
        ["From folder: test", "File: media.mkv"],
    )
    card = sent.await_args.args[1]
    parsed = await Parser(None).parse(card, ParseMode.HTML)
    assert ("🔞 NSFW" in parsed["message"]) == (category == "nsfw")
    assert (progress.latest("upload").get("category") == "nsfw") == (category == "nsfw")
    # A separate video may have the same display filename. Its own category wins.
    next_upload = upload.Uploader(123, "test:2")
    await next_upload.progress_for_pyrogram(
        1024, 2048, Mock(), "Uploading", Mock(), time.time() - 1,
        ["From folder: test", "File: media.mkv"],
    )
    assert "NSFW" not in sent.await_args.args[1]
    assert progress.latest("upload").get("category") is None


async def test_coordinator_passes_label_before_single_and_split_upload(monkeypatch, tmp_path):
    from bot.config import _bot
    from bot.utils import sample_utils

    source = tmp_path / "source.mkv"
    source.write_bytes(b"sample")
    calls = []

    class FakeUploader:
        def __init__(self, *args):
            self.is_cancelled = False
            self.content_category = None

        async def start(self, *args, **kwargs):
            calls.append(self.content_category)
            return SimpleNamespace(id=len(calls))

    monkeypatch.setattr(coordinator, "TelegramUploader", FakeUploader)
    monkeypatch.setattr(_bot, "auto_split_2gb", False)
    kwargs = dict(filepath=str(source), chat_id=1, reply_msg=None, thumb=None,
                  caption="test", message=None, sender_id=1, _id="test:1",
                  targets=["telegram"])
    result = await coordinator.upload_to_all(**kwargs, content_category="nsfw")
    assert result.telegram.success and calls == ["nsfw"]
    result = await coordinator.upload_to_all(**kwargs)
    assert result.telegram.success and calls == ["nsfw", None]
    monkeypatch.setattr(_bot, "auto_split_2gb", True)
    monkeypatch.setattr(sample_utils, "TG_BOT_SPLIT_THRESHOLD_BYTES", 1)
    # Use the repository's real split flow with an isolated tiny synthetic part list.
    parts = [tmp_path / "source.part001.mkv", tmp_path / "source.part002.mkv"]
    for part in parts:
        part.write_bytes(b"x")
    monkeypatch.setattr(sample_utils, "split_file_for_telegram_limit",
                        AsyncMock(return_value=[str(part) for part in parts]))
    result = await coordinator.upload_to_all(**kwargs, content_category="nsfw")
    assert result.telegram.success and calls[-2:] == ["nsfw", "nsfw"]


def test_pipeline_upload_badge_uses_its_job_not_foreground_or_stale_sample(monkeypatch):
    monkeypatch.setattr(progress.conf, "WEB_DASHBOARD_ENABLED", True)
    monkeypatch.setattr(progress, "_samples", {})
    monkeypatch.setattr(api.job_control, "active", None)
    monkeypatch.setattr(api, "get_all_active_encoders", lambda: [])
    manager = UploadPipelineManager()
    def context(category):
        return UploadJobContext(queue_id=(1, 2), chat_id=1, target_chat_id=1,
                                target_c_id=1, enc_id="job", name="media.mkv",
                                fname="media.mkv", out="output.mkv", content_category=category)
    monkeypatch.setattr(api, "upload_pipeline", manager)
    # Last transfer sample belongs to a previous NSFW upload, not the next job.
    progress.transfer("upload", "previous.mkv", 1, 2, category="nsfw")
    manager._active_ctx = context(None)
    assert api.overview()["stages"]["upload"].get("category") is None
    # Shared telemetry is not mutated by the projection.
    assert progress.latest("upload")["category"] == "nsfw"
    manager._active_ctx = context("nsfw")
    assert api.overview()["stages"]["upload"]["category"] == "nsfw"
    monkeypatch.setattr(progress, "_samples", {})
    assert api.overview()["stages"]["upload"] == {"progress": None, "category": "nsfw", "display_name": "output.mkv"}


async def test_upload_progress_displays_friendly_filename_without_folder(monkeypatch):
    monkeypatch.setattr(progress.conf, "WEB_DASHBOARD_ENABLED", True)
    monkeypatch.setattr(progress, "_samples", {})
    uploader = upload.Uploader(123, "test:display-name")
    await uploader.progress_for_pyrogram(
        1024, 2048, None, "Uploading", None, time.time() - 1,
        ["From folder: /private/staging", "File: Final output.mkv"],
    )
    sample = progress.latest("upload", slot=uploader.dashboard_progress)
    assert sample["display_name"] == "Final output.mkv"
    assert "/private/staging" not in str(sample)
