"""
Unit tests for video metadata extraction, thumbnail aspect-ratio resizing, and Telegram upload payload.
"""

import json
import os
import tempfile
import pytest
from unittest.mock import AsyncMock, MagicMock, patch
from PIL import Image

from bot.utils.os_utils import (
    get_video_metadata,
    get_video_thumbnail,
    resize_thumbnail_file,
    prepare_thumbnail,
)
from bot.workers.uploaders.upload import Uploader


@pytest.mark.asyncio
async def test_get_video_metadata_landscape_16_9():
    ffprobe_payload = {
        "format": {"duration": "120.45"},
        "streams": [
            {"codec_type": "video", "width": 1920, "height": 1080}
        ]
    }
    with patch("bot.utils.os_utils.Path.is_file", return_value=True),          patch("bot.utils.os_utils.enshell", new_callable=AsyncMock) as mock_enshell:
        mock_enshell.return_value = (MagicMock(), json.dumps(ffprobe_payload), "")
        dur, width, height = await get_video_metadata("dummy.mkv")
        assert dur == 120
        assert width == 1920
        assert height == 1080


@pytest.mark.asyncio
async def test_get_video_metadata_portrait_9_16():
    ffprobe_payload = {
        "format": {"duration": "45.2"},
        "streams": [
            {"codec_type": "video", "width": 1080, "height": 1920}
        ]
    }
    with patch("bot.utils.os_utils.Path.is_file", return_value=True),          patch("bot.utils.os_utils.enshell", new_callable=AsyncMock) as mock_enshell:
        mock_enshell.return_value = (MagicMock(), json.dumps(ffprobe_payload), "")
        dur, width, height = await get_video_metadata("dummy_vertical.mp4")
        assert dur == 45
        assert width == 1080
        assert height == 1920


@pytest.mark.asyncio
async def test_get_video_metadata_square_1_1():
    ffprobe_payload = {
        "format": {"duration": "15.0"},
        "streams": [
            {"codec_type": "video", "width": 720, "height": 720}
        ]
    }
    with patch("bot.utils.os_utils.Path.is_file", return_value=True),          patch("bot.utils.os_utils.enshell", new_callable=AsyncMock) as mock_enshell:
        mock_enshell.return_value = (MagicMock(), json.dumps(ffprobe_payload), "")
        dur, width, height = await get_video_metadata("square.mp4")
        assert dur == 15
        assert width == 720
        assert height == 720


@pytest.mark.asyncio
async def test_get_video_metadata_rotated_90_degrees():
    # Video encoded 1920x1080 with rotation tag 90 -> Effective 1080x1920
    ffprobe_payload = {
        "format": {"duration": "30.0"},
        "streams": [
            {
                "codec_type": "video",
                "width": 1920,
                "height": 1080,
                "tags": {"rotate": "90"}
            }
        ]
    }
    with patch("bot.utils.os_utils.Path.is_file", return_value=True),          patch("bot.utils.os_utils.enshell", new_callable=AsyncMock) as mock_enshell:
        mock_enshell.return_value = (MagicMock(), json.dumps(ffprobe_payload), "")
        dur, width, height = await get_video_metadata("phone_video.mp4")
        assert dur == 30
        assert width == 1080
        assert height == 1920


@pytest.mark.asyncio
async def test_get_video_metadata_missing_file():
    dur, width, height = await get_video_metadata("non_existent_file.mkv")
    assert dur == 0
    assert width == 0
    assert height == 0


@pytest.mark.asyncio
async def test_get_video_thumbnail_ffmpeg_scale_filter():
    with patch("bot.utils.os_utils.get_video_metadata", new_callable=AsyncMock) as mock_meta,          patch("bot.utils.os_utils.enshell", new_callable=AsyncMock) as mock_enshell,          patch("bot.utils.os_utils.file_exists", return_value=True):
        mock_meta.return_value = (60, 1920, 1080)
        mock_enshell.return_value = (MagicMock(), "", "")

        out = await get_video_thumbnail("test.mkv", output="thumb2.jpg", with_dur=True)
        assert out == ("thumb2.jpg", 60)

        # Verify ffmpeg command includes aspect-ratio scale filter
        cmd_called = mock_enshell.call_args[0][0]
        assert "ffmpeg" in cmd_called
        assert "scale='if(gt(iw,ih),320,-2)':'if(gt(iw,ih),-2,320)'" in cmd_called
        assert "thumb2.jpg" in cmd_called


@pytest.mark.asyncio
async def test_resize_thumbnail_file_landscape():
    with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as f_in,          tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as f_out:
        in_path = f_in.name
        out_path = f_out.name

    try:
        # Create 1920x1080 image (16:9)
        img = Image.new("RGB", (1920, 1080), color=(255, 0, 0))
        img.save(in_path, "JPEG")

        res = await resize_thumbnail_file(in_path, out_path, max_size=320)
        assert res == out_path

        # Verify output dimensions
        with Image.open(out_path) as out_img:
            w, h = out_img.size
            assert w <= 320
            assert h <= 320
            assert w == 320
            assert h == 180  # Exactly 16:9 ratio
    finally:
        if os.path.exists(in_path):
            os.remove(in_path)
        if os.path.exists(out_path):
            os.remove(out_path)


@pytest.mark.asyncio
async def test_resize_thumbnail_file_portrait_poster():
    with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as f_in,          tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as f_out:
        in_path = f_in.name
        out_path = f_out.name

    try:
        # Create 460x650 poster image
        img = Image.new("RGB", (460, 650), color=(0, 255, 0))
        img.save(in_path, "JPEG")

        res = await resize_thumbnail_file(in_path, out_path, max_size=320)
        assert res == out_path

        # Verify output dimensions
        with Image.open(out_path) as out_img:
            w, h = out_img.size
            assert w <= 320
            assert h == 320  # Max dimension is height
            assert w == round(460 * 320 / 650)  # 226
    finally:
        if os.path.exists(in_path):
            os.remove(in_path)
        if os.path.exists(out_path):
            os.remove(out_path)


@pytest.mark.asyncio
async def test_prepare_thumbnail_ignores_custom_thumb():
    with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as f_custom:
        custom_thumb = f_custom.name
        img = Image.new("RGB", (800, 600), color=(0, 0, 255))
        img.save(custom_thumb, "JPEG")

    try:
        with patch("bot.utils.os_utils.get_video_thumbnail", new_callable=AsyncMock) as mock_extract, \
             patch("bot.utils.os_utils.resize_thumbnail_file", new_callable=AsyncMock) as mock_resize:
            mock_extract.return_value = "thumb2.jpg"
            res = await prepare_thumbnail("video.mp4", thum=custom_thumb, output="thumb2.jpg")
            assert res == "thumb2.jpg"
            # resize_thumbnail_file should NOT be called, since thum is ignored
            mock_resize.assert_not_called()
            # get_video_thumbnail SHOULD be called, extracting from video
            mock_extract.assert_called_once_with("video.mp4", output="thumb2.jpg")
    finally:
        if os.path.exists(custom_thumb):
            os.remove(custom_thumb)


@pytest.mark.asyncio
async def test_prepare_thumbnail_no_custom_extracts_video():
    with patch("bot.utils.os_utils.get_video_thumbnail", new_callable=AsyncMock) as mock_extract:
        mock_extract.return_value = "thumb2.jpg"
        res = await prepare_thumbnail("video.mp4", thum=None, output="thumb2.jpg")
        assert res == "thumb2.jpg"
        mock_extract.assert_called_once_with("video.mp4", output="thumb2.jpg")


@pytest.mark.asyncio
async def test_uploader_upload_video_passes_dimensions():
    uploader = Uploader(sender=12345, _id="test_upload")
    mock_reply = MagicMock()
    mock_reply.edit = AsyncMock()

    mock_msg = MagicMock()
    mock_msg.reply_video = AsyncMock()

    class _MockAction:
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            pass

    with patch("bot.workers.uploaders.upload.get_video_metadata", new_callable=AsyncMock) as mock_meta, \
         patch("bot.workers.uploaders.upload.prepare_thumbnail", new_callable=AsyncMock) as mock_prep, \
         patch("bot.workers.uploaders.upload.decode") as mock_decode, \
         patch("bot.workers.uploaders.upload.tele.action", return_value=_MockAction()):

        mock_meta.return_value = (150, 1920, 1080)
        mock_prep.return_value = "thumb2.jpg"

        await uploader.upload_video(
            caption="Test Caption",
            filepath="video.mp4",
            fm="folder/video.mp4",
            from_user_id=12345,
            message=mock_msg,
            reply=mock_reply,
            thum=None,
        )

        mock_msg.reply_video.assert_called_once()
        kwargs = mock_msg.reply_video.call_args[1]
        assert kwargs["video"] == "video.mp4"
        assert kwargs["thumb"] == "thumb2.jpg"
        assert kwargs["duration"] == 150
        assert kwargs["width"] == 1920
        assert kwargs["height"] == 1080
        assert kwargs["supports_streaming"] is True
