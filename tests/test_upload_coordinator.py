"""
Tests for Upload Coordinator covering all destination combinations and failure isolation.
"""

import asyncio
import os
import tempfile
import pytest
from unittest.mock import AsyncMock, patch

from bot.config import conf
from bot.media_gateway import token_store
from bot.workers.uploaders.coordinator import upload_to_all, UploadStageResult, UploadResult


@pytest.fixture
def temp_output_file():
    content = b"sample_encoded_video_data" * 100
    with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as f:
        f.write(content)
        filepath = f.name

    yield filepath

    if os.path.exists(filepath):
        try:
            os.remove(filepath)
        except Exception:
            pass


@pytest.mark.asyncio
async def test_coordinator_telegram_only(temp_output_file):
    conf.UPLOAD_TARGETS = ["telegram"]

    mock_msg = AsyncMock()
    with patch("bot.workers.uploaders.coordinator._upload_telegram") as mock_tg:
        mock_tg.return_value = UploadResult(
            destination="telegram",
            success=True,
            state="SUCCESS",
            message=mock_msg,
        )

        stage: UploadStageResult = await upload_to_all(
            filepath=temp_output_file,
            chat_id=12345,
            reply_msg=mock_msg,
            thumb="",
            caption="test",
            message=mock_msg,
            sender_id=123,
            _id="job_tg_only",
        )

        assert stage.telegram is not None
        assert stage.telegram.success is True
        assert stage.turbo is None
        assert stage.dood is None
        assert stage.overall_success is True
        assert stage.overall_status == "SUCCESS"
        assert stage.has_remote_consumers is False


@pytest.mark.asyncio
async def test_coordinator_turbo_only(temp_output_file):
    conf.UPLOAD_TARGETS = ["turbo"]
    conf.PUBLIC_BASE_URL = "https://gateway.example.com"
    conf.TURBO_API_KEY = "test_turbo"

    with patch("bot.workers.uploaders.coordinator._upload_turbo") as mock_turbo:
        mock_turbo.return_value = UploadResult(
            destination="turbo",
            success=True,
            state="REMOTE_ACCEPTED",
            total_slots="10",
            used_slots="1",
        )

        stage: UploadStageResult = await upload_to_all(
            filepath=temp_output_file,
            chat_id=12345,
            reply_msg=None,
            thumb="",
            caption="test",
            message=None,
            sender_id=123,
            _id="job_turbo_only",
        )

        assert stage.telegram is None
        assert stage.turbo is not None
        assert stage.turbo.success is True
        assert stage.turbo.state == "REMOTE_ACCEPTED"
        assert stage.dood is None
        assert stage.overall_success is True
        assert stage.has_remote_consumers is True
        assert stage.media_token is not None


@pytest.mark.asyncio
async def test_coordinator_dood_only(temp_output_file):
    conf.UPLOAD_TARGETS = ["dood"]
    conf.PUBLIC_BASE_URL = "https://gateway.example.com"
    conf.DOOD_API_KEY = "test_dood"

    with patch("bot.workers.uploaders.coordinator._upload_dood") as mock_dood:
        mock_dood.return_value = UploadResult(
            destination="dood",
            success=True,
            state="REMOTE_ACCEPTED",
            filecode="dood_code_1",
        )

        stage: UploadStageResult = await upload_to_all(
            filepath=temp_output_file,
            chat_id=12345,
            reply_msg=None,
            thumb="",
            caption="test",
            message=None,
            sender_id=123,
            _id="job_dood_only",
        )

        assert stage.telegram is None
        assert stage.turbo is None
        assert stage.dood is not None
        assert stage.dood.success is True
        assert stage.dood.filecode == "dood_code_1"
        assert stage.overall_success is True
        assert stage.has_remote_consumers is True


@pytest.mark.asyncio
async def test_coordinator_telegram_and_turbo(temp_output_file):
    conf.UPLOAD_TARGETS = ["telegram", "turbo"]
    conf.PUBLIC_BASE_URL = "https://gateway.example.com"
    conf.TURBO_API_KEY = "test_turbo"

    with patch("bot.workers.uploaders.coordinator._upload_telegram") as mock_tg, \
         patch("bot.workers.uploaders.coordinator._upload_turbo") as mock_turbo:

        mock_tg.return_value = UploadResult(destination="telegram", success=True, state="SUCCESS")
        mock_turbo.return_value = UploadResult(destination="turbo", success=True, state="REMOTE_ACCEPTED")

        stage = await upload_to_all(
            filepath=temp_output_file,
            chat_id=12345,
            reply_msg=None,
            thumb="",
            caption="test",
            message=None,
            sender_id=123,
            _id="job_tg_turbo",
        )

        assert stage.telegram.success is True
        assert stage.turbo.success is True
        assert stage.dood is None
        assert stage.overall_success is True
        assert stage.has_remote_consumers is True


@pytest.mark.asyncio
async def test_coordinator_telegram_and_dood(temp_output_file):
    conf.UPLOAD_TARGETS = ["telegram", "dood"]
    conf.PUBLIC_BASE_URL = "https://gateway.example.com"
    conf.DOOD_API_KEY = "test_dood"

    with patch("bot.workers.uploaders.coordinator._upload_telegram") as mock_tg, \
         patch("bot.workers.uploaders.coordinator._upload_dood") as mock_dood:

        mock_tg.return_value = UploadResult(destination="telegram", success=True, state="SUCCESS")
        mock_dood.return_value = UploadResult(destination="dood", success=True, state="REMOTE_ACCEPTED", filecode="d1")

        stage = await upload_to_all(
            filepath=temp_output_file,
            chat_id=12345,
            reply_msg=None,
            thumb="",
            caption="test",
            message=None,
            sender_id=123,
            _id="job_tg_dood",
        )

        assert stage.telegram.success is True
        assert stage.turbo is None
        assert stage.dood.success is True
        assert stage.overall_success is True
        assert stage.has_remote_consumers is True


@pytest.mark.asyncio
async def test_coordinator_turbo_and_dood(temp_output_file):
    conf.UPLOAD_TARGETS = ["turbo", "dood"]
    conf.PUBLIC_BASE_URL = "https://gateway.example.com"
    conf.TURBO_API_KEY = "test_turbo"
    conf.DOOD_API_KEY = "test_dood"

    with patch("bot.workers.uploaders.coordinator._upload_turbo") as mock_turbo, \
         patch("bot.workers.uploaders.coordinator._upload_dood") as mock_dood:

        mock_turbo.return_value = UploadResult(destination="turbo", success=True, state="REMOTE_ACCEPTED")
        mock_dood.return_value = UploadResult(destination="dood", success=True, state="REMOTE_ACCEPTED", filecode="d1")

        stage = await upload_to_all(
            filepath=temp_output_file,
            chat_id=12345,
            reply_msg=None,
            thumb="",
            caption="test",
            message=None,
            sender_id=123,
            _id="job_turbo_dood",
        )

        assert stage.telegram is None
        assert stage.turbo.success is True
        assert stage.dood.success is True
        assert stage.overall_success is True
        assert stage.has_remote_consumers is True


@pytest.mark.asyncio
async def test_coordinator_all_three_targets(temp_output_file):
    conf.UPLOAD_TARGETS = ["telegram", "turbo", "dood"]
    conf.PUBLIC_BASE_URL = "https://gateway.example.com"
    conf.TURBO_API_KEY = "test_turbo"
    conf.DOOD_API_KEY = "test_dood"

    with patch("bot.workers.uploaders.coordinator._upload_telegram") as mock_tg, \
         patch("bot.workers.uploaders.coordinator._upload_turbo") as mock_turbo, \
         patch("bot.workers.uploaders.coordinator._upload_dood") as mock_dood:

        mock_tg.return_value = UploadResult(destination="telegram", success=True, state="SUCCESS")
        mock_turbo.return_value = UploadResult(destination="turbo", success=True, state="REMOTE_ACCEPTED")
        mock_dood.return_value = UploadResult(destination="dood", success=True, state="REMOTE_ACCEPTED", filecode="d1")

        stage = await upload_to_all(
            filepath=temp_output_file,
            chat_id=12345,
            reply_msg=None,
            thumb="",
            caption="test",
            message=None,
            sender_id=123,
            _id="job_all_three",
        )

        assert stage.telegram.success is True
        assert stage.turbo.success is True
        assert stage.dood.success is True
        assert stage.overall_success is True
        assert stage.has_remote_consumers is True


@pytest.mark.asyncio
async def test_coordinator_failure_isolation(temp_output_file):
    conf.UPLOAD_TARGETS = ["telegram", "turbo", "dood"]
    conf.PUBLIC_BASE_URL = "https://gateway.example.com"
    conf.TURBO_API_KEY = "test_turbo"
    conf.DOOD_API_KEY = "test_dood"

    # Telegram fails, Turbo succeeds, Dood fails -> Partial Success
    with patch("bot.workers.uploaders.coordinator._upload_telegram") as mock_tg, \
         patch("bot.workers.uploaders.coordinator._upload_turbo") as mock_turbo, \
         patch("bot.workers.uploaders.coordinator._upload_dood") as mock_dood:

        mock_tg.return_value = UploadResult(destination="telegram", success=False, state="FAILED", error="FloodWait")
        mock_turbo.return_value = UploadResult(destination="turbo", success=True, state="REMOTE_ACCEPTED")
        mock_dood.return_value = UploadResult(destination="dood", success=False, state="FAILED", error="Network timeout")

        stage = await upload_to_all(
            filepath=temp_output_file,
            chat_id=12345,
            reply_msg=None,
            thumb="",
            caption="test",
            message=None,
            sender_id=123,
            _id="job_fail_iso",
        )

        assert stage.telegram.success is False
        assert stage.turbo.success is True
        assert stage.dood.success is False
        assert stage.overall_success is True
        assert stage.overall_status == "PENDING_REMOTE"
        assert stage.has_remote_consumers is True


@pytest.mark.asyncio
async def test_coordinator_missing_public_base_url(temp_output_file):
    conf.UPLOAD_TARGETS = ["turbo", "dood"]
    conf.PUBLIC_BASE_URL = None  # Missing!
    conf.TURBO_API_KEY = "test_turbo"
    conf.DOOD_API_KEY = "test_dood"

    stage = await upload_to_all(
        filepath=temp_output_file,
        chat_id=12345,
        reply_msg=None,
        thumb="",
        caption="test",
        message=None,
        sender_id=123,
        _id="job_no_url",
    )

    assert stage.turbo.success is False
    assert "PUBLIC_BASE_URL is not configured" in stage.turbo.error
    assert stage.dood.success is False
    assert "PUBLIC_BASE_URL is not configured" in stage.dood.error
    assert stage.overall_success is False
    assert stage.overall_status == "FAILED"
    assert stage.has_remote_consumers is False
