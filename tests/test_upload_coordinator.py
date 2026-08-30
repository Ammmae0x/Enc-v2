"""
Unit tests for Multi-Destination Direct UploadCoordinator (100% offline mocks).
"""

import os
import tempfile
import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from bot.config import conf
from bot.workers.uploaders.coordinator import (
    UploadStageResult,
    UploadResult,
    upload_to_all,
)
from bot.workers.uploaders.dood import DoodUploadResult
from bot.workers.uploaders.turbo import TurboUploadResult


@pytest.fixture
def temp_output_file():
    with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as f:
        f.write(b"SAMPLE_FINAL_ENCODED_VIDEO_DATA" * 50)
        filepath = f.name
    yield filepath
    if os.path.exists(filepath):
        os.remove(filepath)


@pytest.fixture
def mock_tg_msg():
    msg = MagicMock()
    msg.id = 12345
    msg.chat.id = -100123456789
    return msg


@pytest.mark.asyncio
async def test_coordinator_telegram_only(temp_output_file, mock_tg_msg):
    with patch.object(conf, "UPLOAD_TARGETS", ["telegram"]), \
         patch("bot.workers.uploaders.coordinator._upload_telegram", new_callable=AsyncMock) as mock_tg:

        mock_tg.return_value = UploadResult(
            destination="telegram",
            success=True,
            state="SUCCESS",
            message=mock_tg_msg,
        )

        stage = await upload_to_all(
            filepath=temp_output_file,
            chat_id=123,
            reply_msg=mock_tg_msg,
            thumb="thumb.jpg",
            caption="test_caption",
            message=mock_tg_msg,
            sender_id=777,
            _id="job_1",
        )

        assert stage.overall_success is True
        assert stage.overall_status == "SUCCESS"
        assert stage.telegram is not None and stage.telegram.success is True
        assert stage.turbo is None
        assert stage.dood is None
        assert mock_tg.call_count == 1


@pytest.mark.asyncio
async def test_coordinator_turbo_only(temp_output_file, mock_tg_msg):
    with patch.object(conf, "UPLOAD_TARGETS", ["turbo"]), \
         patch("bot.workers.uploaders.coordinator.upload_to_turbo_direct", new_callable=AsyncMock) as mock_turbo:

        mock_turbo.return_value = TurboUploadResult(
            success=True,
            state="SUCCESS",
            video_id="turbo_id_123",
            filecode="turbo_id_123",
            title="video.mp4",
        )

        stage = await upload_to_all(
            filepath=temp_output_file,
            chat_id=123,
            reply_msg=mock_tg_msg,
            thumb="thumb.jpg",
            caption="test_caption",
            message=mock_tg_msg,
            sender_id=777,
            _id="job_2",
        )

        assert stage.overall_success is True
        assert stage.overall_status == "SUCCESS"
        assert stage.telegram is None
        assert stage.turbo is not None and stage.turbo.success is True
        assert stage.turbo.video_id == "turbo_id_123"
        assert stage.dood is None


@pytest.mark.asyncio
async def test_coordinator_dood_only(temp_output_file, mock_tg_msg):
    with patch.object(conf, "UPLOAD_TARGETS", ["dood"]), \
         patch("bot.workers.uploaders.coordinator.upload_to_dood_direct", new_callable=AsyncMock) as mock_dood:

        mock_dood.return_value = DoodUploadResult(
            success=True,
            state="SUCCESS",
            filecode="dood_code_456",
            download_url="https://dood.to/d/dood_code_456",
            title="video.mp4",
        )

        stage = await upload_to_all(
            filepath=temp_output_file,
            chat_id=123,
            reply_msg=mock_tg_msg,
            thumb="thumb.jpg",
            caption="test_caption",
            message=mock_tg_msg,
            sender_id=777,
            _id="job_3",
        )

        assert stage.overall_success is True
        assert stage.overall_status == "SUCCESS"
        assert stage.telegram is None
        assert stage.turbo is None
        assert stage.dood is not None and stage.dood.success is True
        assert stage.dood.filecode == "dood_code_456"


@pytest.mark.asyncio
async def test_coordinator_all_three_destinations(temp_output_file, mock_tg_msg):
    with patch.object(conf, "UPLOAD_TARGETS", ["telegram", "turbo", "dood"]), \
         patch("bot.workers.uploaders.coordinator._upload_telegram", new_callable=AsyncMock) as mock_tg, \
         patch("bot.workers.uploaders.coordinator.upload_to_turbo_direct", new_callable=AsyncMock) as mock_turbo, \
         patch("bot.workers.uploaders.coordinator.upload_to_dood_direct", new_callable=AsyncMock) as mock_dood:

        mock_tg.return_value = UploadResult(
            destination="telegram",
            success=True,
            state="SUCCESS",
            message=mock_tg_msg,
        )
        mock_turbo.return_value = TurboUploadResult(
            success=True,
            state="SUCCESS",
            video_id="turbo_111",
            title="video.mp4",
        )
        mock_dood.return_value = DoodUploadResult(
            success=True,
            state="SUCCESS",
            filecode="dood_222",
            title="video.mp4",
        )

        stage = await upload_to_all(
            filepath=temp_output_file,
            chat_id=123,
            reply_msg=mock_tg_msg,
            thumb="thumb.jpg",
            caption="test_caption",
            message=mock_tg_msg,
            sender_id=777,
            _id="job_4",
        )

        assert stage.overall_success is True
        assert stage.overall_status == "SUCCESS"
        assert stage.telegram.success is True
        assert stage.turbo.success is True
        assert stage.dood.success is True


@pytest.mark.asyncio
async def test_coordinator_failure_isolation(temp_output_file, mock_tg_msg):
    # Telegram succeeds, Turbo fails, Dood succeeds -> overall PARTIAL_SUCCESS
    with patch.object(conf, "UPLOAD_TARGETS", ["telegram", "turbo", "dood"]), \
         patch("bot.workers.uploaders.coordinator._upload_telegram", new_callable=AsyncMock) as mock_tg, \
         patch("bot.workers.uploaders.coordinator.upload_to_turbo_direct", new_callable=AsyncMock) as mock_turbo, \
         patch("bot.workers.uploaders.coordinator.upload_to_dood_direct", new_callable=AsyncMock) as mock_dood:

        mock_tg.return_value = UploadResult(
            destination="telegram",
            success=True,
            state="SUCCESS",
            message=mock_tg_msg,
        )
        mock_turbo.return_value = TurboUploadResult(
            success=False,
            state="FAILED",
            error="Turbo server down",
        )
        mock_dood.return_value = DoodUploadResult(
            success=True,
            state="SUCCESS",
            filecode="dood_isolated_333",
            title="video.mp4",
        )

        stage = await upload_to_all(
            filepath=temp_output_file,
            chat_id=123,
            reply_msg=mock_tg_msg,
            thumb="thumb.jpg",
            caption="test_caption",
            message=mock_tg_msg,
            sender_id=777,
            _id="job_iso",
        )

        assert stage.overall_success is True
        assert stage.overall_status == "PARTIAL_SUCCESS"
        assert stage.telegram.success is True
        assert stage.turbo.success is False
        assert stage.dood.success is True
        assert "Reason: Turbo server down" in stage.summary
