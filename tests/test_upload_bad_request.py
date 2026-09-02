import asyncio
import pytest
from unittest.mock import AsyncMock, MagicMock, patch
from pyrogram.errors import BadRequest, FloodWait

from bot.workers.uploaders.upload import Uploader


@pytest.mark.asyncio
async def test_uploader_bad_request_terminates_without_recursion():
    """
    Verify that Uploader.start() immediately terminates upon receiving
    pyro_errors.BadRequest instead of recursively calling itself forever.
    """
    uploader = Uploader(sender=123, _id="test:1")
    message = MagicMock()
    reply = MagicMock()
    reply.edit = AsyncMock()

    # Configure message.reply_document to raise BadRequest
    message.reply_document = AsyncMock(side_effect=BadRequest("MEDIA_CAPTION_TOO_LONG"))

    with patch("bot.workers.uploaders.upload.conf.UAV", False),          patch("bot.workers.uploaders.upload.file_exists", return_value=True),          patch("bot.workers.uploaders.upload.code"),          patch("bot.workers.uploaders.upload.decode"),          patch("bot.workers.uploaders.upload.tele.action"):

        result = await uploader.start(
            from_user_id=123,
            filepath="dummy.mp4",
            reply=reply,
            thum=None,
            caption="test caption",
            message=message,
        )

    assert result is None
    assert uploader.upload_error is not None
    assert "BadRequest" in uploader.upload_error
    # Document reply should only have been attempted once (no infinite retry)
    assert message.reply_document.call_count == 1


@pytest.mark.asyncio
async def test_uploader_floodwait_bounds_retries():
    """
    Verify that Uploader.start() bounds retries to max_retries on repeated FloodWait.
    """
    uploader = Uploader(sender=123, _id="test:2")
    uploader.max_retries = 2
    message = MagicMock()
    reply = MagicMock()
    reply.edit = AsyncMock()

    fw_err = FloodWait(value=0)
    message.reply_document = AsyncMock(side_effect=fw_err)

    with patch("bot.workers.uploaders.upload.conf.UAV", False),          patch("bot.workers.uploaders.upload.file_exists", return_value=True),          patch("bot.workers.uploaders.upload.code"),          patch("bot.workers.uploaders.upload.decode"),          patch("bot.workers.uploaders.upload.tele.action"),          patch("bot.workers.uploaders.upload.tg_gate.record_flood_wait", new_callable=AsyncMock),          patch("asyncio.sleep", new_callable=AsyncMock):

        result = await uploader.start(
            from_user_id=123,
            filepath="dummy.mp4",
            reply=reply,
            thum=None,
            caption="test caption",
            message=message,
        )

    assert result is None
    assert uploader.upload_error is not None
    assert "FloodWait exceeded max retries" in uploader.upload_error
    assert message.reply_document.call_count == 2
