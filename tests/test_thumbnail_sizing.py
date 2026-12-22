"""
Unit tests for video metadata extraction, improved thumbnail frame selection,
aspect-ratio resizing, and Telegram upload payload.
"""

import json
import os
from pathlib import Path
import tempfile
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from PIL import Image

from bot.utils.os_utils import (
    get_candidate_thumbnail_timestamps,
    get_video_metadata,
    get_video_thumbnail,
    is_image_blank_or_black,
    prepare_thumbnail,
    resize_thumbnail_file,
)
from bot.workers.uploaders.upload import Uploader

# ============================================================================
# 1. Metadata Extraction Tests (Aspect Ratio, Rotation, Edge Cases)
# ============================================================================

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


# ============================================================================
# 2. Candidate Timestamps & Black/Blank Detection Tests
# ============================================================================

def test_get_candidate_thumbnail_timestamps_long_video():
    # Long video (120s): samples active scenes (35%, 50%, 65%, 20%, 80%, 15%)
    ts = get_candidate_thumbnail_timestamps(120.0)
    assert ts == [42.0, 60.0, 78.0, 24.0, 96.0, 18.0]
    # Ensure all timestamps are within video duration and avoid very start (0) and end (120)
    for t in ts:
        assert 0 < t < 120.0


def test_get_candidate_thumbnail_timestamps_short_video():
    # Short video (6s): samples 50%, 25%, 75%, 0
    ts = get_candidate_thumbnail_timestamps(6.0)
    assert ts == [3.0, 1.5, 4.5, 0.0]


def test_get_candidate_thumbnail_timestamps_very_short_clip():
    # 1.5s clip: samples 50% and 0
    ts = get_candidate_thumbnail_timestamps(1.5)
    assert ts == [0.75, 0.0]


def test_get_candidate_thumbnail_timestamps_zero_or_invalid():
    # Zero or invalid: safe defaults [3.0, 1.0, 0.0]
    ts_zero = get_candidate_thumbnail_timestamps(0)
    assert ts_zero == [3.0, 1.0, 0.0]

    ts_none = get_candidate_thumbnail_timestamps(None)
    assert ts_none == [3.0, 1.0, 0.0]


def test_is_image_blank_or_black_detection():
    with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as f_black,          tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as f_fade,          tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as f_white,          tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as f_valid:
        p_black = f_black.name
        p_fade = f_fade.name
        p_white = f_white.name
        p_valid = f_valid.name

    try:
        # 1. Pure black image
        Image.new("RGB", (320, 180), (0, 0, 0)).save(p_black, "JPEG")
        assert is_image_blank_or_black(p_black) is True

        # 2. Dark fade-to-black image (very low brightness)
        Image.new("RGB", (320, 180), (6, 6, 6)).save(p_fade, "JPEG")
        assert is_image_blank_or_black(p_fade) is True

        # 3. Solid blank white frame (no contrast)
        Image.new("RGB", (320, 180), (255, 255, 255)).save(p_white, "JPEG")
        assert is_image_blank_or_black(p_white) is True

        # 4. Valid representative scene frame
        valid_img = Image.new("RGB", (320, 180), (100, 150, 200))
        for x in range(0, 320, 10):
            for y in range(0, 180, 10):
                valid_img.putpixel((x, y), (240, 50, 80))
        valid_img.save(p_valid, "JPEG")
        assert is_image_blank_or_black(p_valid) is False
    finally:
        for p in (p_black, p_fade, p_white, p_valid):
            if os.path.exists(p):
                os.remove(p)


# ============================================================================
# 3. Improved Frame Selection Execution & Fallback Tests
# ============================================================================

@pytest.mark.asyncio
async def test_get_video_thumbnail_skips_black_frame_and_uses_clean_candidate():
    with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as f_out:
        out_path = f_out.name

    try:
        call_count = 0

        async def fake_enshell(cmd):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                # First candidate at 35% produces a black frame (e.g. intro/fade)
                Image.new("RGB", (320, 180), (0, 0, 0)).save(cmd[-2], "JPEG")
            else:
                # Second candidate produces a clean representative scene
                valid_img = Image.new("RGB", (320, 180), (120, 180, 220))
                for i in range(50):
                    valid_img.putpixel((i, i), (255, 0, 0))
                valid_img.save(cmd[-2], "JPEG")
            return (MagicMock(), "", "")

        with patch("bot.utils.os_utils.get_video_metadata", new_callable=AsyncMock) as mock_meta,              patch("bot.utils.os_utils.enshell", side_effect=fake_enshell):
            mock_meta.return_value = (100, 1920, 1080)

            result = await get_video_thumbnail("video.mp4", output=out_path, with_dur=True)
            assert result == (out_path, 100)
            # Candidate 1 was rejected and candidate 2 was evaluated and accepted!
            assert call_count == 2
    finally:
        if os.path.exists(out_path):
            os.remove(out_path)


@pytest.mark.asyncio
async def test_get_video_thumbnail_fallback_when_no_candidate_produced():
    with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as f_out:
        out_path = f_out.name
    os.remove(out_path)  # Start with no output so the fixture actually reaches the fallback.

    try:
        call_cmds = []

        async def fake_enshell(cmd):
            cmd_text = " ".join(str(x) for x in cmd) if isinstance(cmd, (list, tuple)) else str(cmd)
            call_cmds.append(cmd_text)
            # In the fallback step, write the output file
            if "thumbnail=30" not in cmd_text:
                Image.new("RGB", (320, 180), (100, 100, 100)).save(cmd[-2], "JPEG")
            return (MagicMock(), "", "")

        with patch("bot.utils.os_utils.get_video_metadata", new_callable=AsyncMock) as mock_meta,              patch("bot.utils.os_utils.enshell", side_effect=fake_enshell),              patch("bot.utils.os_utils.file_exists", side_effect=lambda p: os.path.exists(p)):
            mock_meta.return_value = (60, 1920, 1080)

            result = await get_video_thumbnail("video.mp4", output=out_path, with_dur=False)
            assert result == out_path

            # Verify that fallback command without thumbnail=30 was attempted
            assert any("setsar=1" in c and "thumbnail=30" not in c for c in call_cmds)
    finally:
        if os.path.exists(out_path):
            os.remove(out_path)


@pytest.mark.asyncio
async def test_get_video_thumbnail_ffmpeg_scale_filter_and_thumbnail_batch(tmp_path):
    with patch("bot.utils.os_utils.get_video_metadata", new_callable=AsyncMock) as mock_meta,          patch("bot.utils.os_utils.enshell", new_callable=AsyncMock) as mock_enshell,          patch("bot.utils.os_utils.file_exists", return_value=True),          patch("bot.utils.os_utils.is_image_blank_or_black", return_value=False):
        mock_meta.return_value = (60, 1920, 1080)
        async def fake_enshell(cmd):
            Image.new("RGB", (320, 180), (100, 100, 100)).save(cmd[-2], "JPEG")
            return (MagicMock(returncode=0), "", "")

        mock_enshell.side_effect = fake_enshell
        path = str(tmp_path / "thumb2.jpg")
        out = await get_video_thumbnail("test.mkv", output=path, with_dur=True)
        assert out == (path, 60)

        # Verify ffmpeg command includes thumbnail=30 batch filter and aspect-ratio scale filter
        raw_cmd = mock_enshell.call_args[0][0]
        cmd_called = " ".join(str(x) for x in raw_cmd) if isinstance(raw_cmd, (list, tuple)) else str(raw_cmd)
        assert "ffmpeg" in cmd_called
        assert "thumbnail=30" in cmd_called
        assert "scale=" in cmd_called and "setsar=1" in cmd_called
        assert cmd_called.index("setsar=1") < cmd_called.index("thumbnail=30")
        assert Path(raw_cmd[-2]).parent == tmp_path
        assert raw_cmd[-2] != path
        assert not Path(raw_cmd[-2]).exists()


# ============================================================================
# 4. Aspect Ratio & Dimension Resizing Tests
# ============================================================================

@pytest.mark.asyncio
async def test_resize_thumbnail_file_landscape_16_9():
    with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as f_in,          tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as f_out:
        in_path = f_in.name
        out_path = f_out.name

    try:
        # Create 1920x1080 image (16:9)
        img = Image.new("RGB", (1920, 1080), color=(255, 0, 0))
        img.save(in_path, "JPEG")

        res = await resize_thumbnail_file(in_path, out_path, max_size=320)
        assert res == out_path

        with Image.open(out_path) as out_img:
            w, h = out_img.size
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


# ============================================================================
# 5. Thumbnail Source & Upload Dispatch Tests
# ============================================================================

@pytest.mark.asyncio
async def test_prepare_thumbnail_ignores_custom_thumb_and_extracts_video():
    with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as f_custom:
        custom_thumb = f_custom.name
        img = Image.new("RGB", (800, 600), color=(0, 0, 255))
        img.save(custom_thumb, "JPEG")

    try:
        with patch("bot.utils.os_utils.get_video_thumbnail", new_callable=AsyncMock) as mock_extract,              patch("bot.utils.os_utils.resize_thumbnail_file", new_callable=AsyncMock) as mock_resize:
            mock_extract.return_value = "thumb2.jpg"
            res = await prepare_thumbnail("video.mp4", thum=custom_thumb, output="thumb2.jpg")
            assert res == "thumb2.jpg"
            # External thumbnail must NEVER be resized or used
            mock_resize.assert_not_called()
            # Must extract directly from the video file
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
async def test_uploader_upload_video_passes_dimensions_and_video_thumbnail():
    uploader = Uploader(sender=12345, _id="test_upload")
    mock_reply = MagicMock()
    mock_reply.edit = AsyncMock()

    mock_msg = MagicMock()
    mock_msg.reply_video = AsyncMock()

    with patch("bot.workers.uploaders.upload.get_video_metadata", new_callable=AsyncMock) as mock_meta,          patch("bot.workers.uploaders.upload.prepare_thumbnail", new_callable=AsyncMock) as mock_prep,          patch("bot.workers.uploaders.upload.decode"):

        mock_meta.return_value = (150, 1920, 1080)
        mock_prep.return_value = "thumb2.jpg"

        await uploader.upload_video(
            caption="Test Caption",
            filepath="video.mp4",
            fm="folder/video.mp4",
            from_user_id=12345,
            message=mock_msg,
            reply=mock_reply,
            thum="poster.jpg",
        )

        mock_msg.reply_video.assert_called_once()
        kwargs = mock_msg.reply_video.call_args[1]
        assert kwargs["video"] == "video.mp4"
        assert kwargs["thumb"] == "thumb2.jpg"
        assert kwargs["duration"] == 150
        assert kwargs["width"] == 1920
        assert kwargs["height"] == 1080
        assert kwargs["supports_streaming"] is True
