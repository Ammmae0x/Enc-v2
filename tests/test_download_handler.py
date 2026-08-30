"""
Tests for Telegram Downloader lifecycle and error handling using mock objects (offline, 0 live network calls).
"""

import asyncio
import os
import tempfile
import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from pyrogram.errors import BadRequest, FloodWait
from bot.workers.downloaders.download import Downloader


@pytest.fixture
def mock_message():
    msg = MagicMock()
    msg.id = 1001
    msg.chat.id = 2002
    msg.media = "MessageMediaType.VIDEO"
    return msg


@pytest.fixture
def temp_dl_file():
    with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as f:
        f.write(b"mock_download_data" * 50)
        filepath = f.name

    yield filepath

    if os.path.exists(filepath):
        try:
            os.remove(filepath)
        except Exception:
            pass


@pytest.mark.asyncio
async def test_downloader_normal_lifecycle(mock_message, temp_dl_file):
    dl = Downloader(sender=123, lc=None, _id="test_dl_1")
    dl.log_download = AsyncMock()
    dl.wait = AsyncMock()

    with patch("bot.workers.downloaders.download.pyro.download_media", new_callable=AsyncMock) as mock_dl:
        mock_dl.return_value = temp_dl_file

        result = await dl.start(
            dl=os.path.basename(temp_dl_file),
            file=None,
            message=mock_message,
            e=None,
        )

        assert result == temp_dl_file
        assert dl.download_error is None
        assert mock_dl.call_count == 1


@pytest.mark.asyncio
async def test_downloader_zero_byte_detection(mock_message):
    # Create empty 0-byte file
    with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as f:
        empty_path = f.name

    try:
        dl = Downloader(sender=123, lc=None, _id="test_dl_zero")
        dl.log_download = AsyncMock()
        dl.wait = AsyncMock()

        with patch("bot.workers.downloaders.download.pyro.download_media", new_callable=AsyncMock) as mock_dl:
            mock_dl.return_value = empty_path

            result = await dl.start(
                dl=os.path.basename(empty_path),
                file=None,
                message=mock_message,
                e=None,
            )

            assert result is None
            assert "failed or timed out" in dl.download_error
            assert mock_dl.call_count == 1
    finally:
        if os.path.exists(empty_path):
            os.remove(empty_path)


@pytest.mark.asyncio
async def test_downloader_bad_request_no_infinite_loop(mock_message):
    dl = Downloader(sender=123, lc=None, _id="test_dl_badreq")
    dl.log_download = AsyncMock()

    with patch("bot.workers.downloaders.download.pyro.download_media", new_callable=AsyncMock) as mock_dl:
        mock_dl.side_effect = BadRequest("FILE_REFERENCE_EXPIRED")

        result = await dl.start(
            dl="sample.mp4",
            file=None,
            message=mock_message,
            e=None,
        )

        assert result is None
        assert "FILE_REFERENCE_EXPIRED" in dl.download_error
        assert mock_dl.call_count == 1  # Strictly called ONCE, no infinite recursion!


@pytest.mark.asyncio
async def test_downloader_cancellation(mock_message, temp_dl_file):
    dl = Downloader(sender=123, lc=None, _id="test_dl_cancel")
    dl.log_download = AsyncMock()
    dl.wait = AsyncMock()
    dl.is_cancelled = True

    with patch("bot.workers.downloaders.download.pyro.download_media", new_callable=AsyncMock) as mock_dl:
        mock_dl.return_value = temp_dl_file

        result = await dl.start(
            dl=os.path.basename(temp_dl_file),
            file=None,
            message=mock_message,
            e=None,
        )

        assert result is None
        assert mock_dl.call_count == 1
