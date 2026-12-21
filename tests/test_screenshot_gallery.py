import os
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from PIL import Image
from pyrogram.errors import BadRequest, FloodWait

from bot.utils.screenshot_utils import (
    calculate_screenshot_timestamps,
    cleanup_screenshots,
    format_timestamp,
    generate_screenshots,
    overlay_timestamp_badge,
)
from bot.workers.uploaders.gallery import upload_screenshot_gallery


def test_calculate_screenshot_timestamps_normal_video():
    """
    Verify that calculate_screenshot_timestamps returns exactly 10 strictly
    increasing timestamps for normal videos that never exceed duration.
    """
    duration = 120.0
    ts_list = calculate_screenshot_timestamps(duration, count=10)

    assert len(ts_list) == 10
    assert all(0 <= t <= duration for t in ts_list)

    # Strictly monotonic ascending
    for i in range(1, len(ts_list)):
        assert ts_list[i] > ts_list[i - 1]

    # Safe margins from edges
    assert ts_list[0] >= 0.15
    assert ts_list[-1] <= duration - 0.15


def test_calculate_screenshot_timestamps_short_video_handling():
    """
    Verify that short videos adaptively determine the maximum visually distinct
    frame count without manufacturing duplicate frames.
    """
    # 6s video -> 10 frames (~0.55s apart)
    ts_6s = calculate_screenshot_timestamps(6.0, count=10)
    assert len(ts_6s) == 10
    for i in range(1, len(ts_6s)):
        assert ts_6s[i] > ts_6s[i - 1]

    # 3s video -> 6 frames (~0.43s apart)
    ts_3s = calculate_screenshot_timestamps(3.0, count=10)
    assert len(ts_3s) == 6
    for i in range(1, len(ts_3s)):
        assert ts_3s[i] > ts_3s[i - 1]

    # 1s video -> 2 frames
    ts_1s = calculate_screenshot_timestamps(1.0, count=10)
    assert len(ts_1s) == 2

    # 0.4s micro-clip -> 1 frame (midpoint)
    ts_sub = calculate_screenshot_timestamps(0.4, count=10)
    assert len(ts_sub) == 1
    assert 0 < ts_sub[0] < 0.4

    # 0 or negative duration -> empty list
    assert calculate_screenshot_timestamps(0.0, count=10) == []
    assert calculate_screenshot_timestamps(-5.0, count=10) == []


def test_format_timestamp():
    """
    Verify MM:SS and HH:MM:SS formatting.
    """
    assert format_timestamp(45, 120) == "00:45"
    assert format_timestamp(312, 1200) == "05:12"
    assert format_timestamp(3665, 7200) == "01:01:05"
    assert format_timestamp(7200, 7200) == "02:00:00"


def test_overlay_timestamp_badge_atomic_and_safe(tmp_path):
    """
    Verify that overlay_timestamp_badge safely adds badge without corrupting
    the original image if Pillow errors.
    """
    img_path = str(tmp_path / "test_frame.jpg")
    img = Image.new("RGB", (640, 360), color=(100, 100, 150))
    img.save(img_path, "JPEG")

    os.path.getsize(img_path)
    result = overlay_timestamp_badge(img_path, "02:30", title="Test Ep 1")

    assert result is True
    assert os.path.exists(img_path)
    assert os.path.getsize(img_path) > 0

    # Verify fallback on nonexistent or invalid file
    assert overlay_timestamp_badge("nonexistent.jpg", "00:00") is False


@pytest.mark.asyncio
async def test_generate_screenshots_fallback_on_failed_timestamp(tmp_path):
    """
    Verify that if a frame extraction at a primary timestamp fails,
    generate_screenshots attempts replacement timestamps and still
    achieves the requested count while preserving chronological order.
    """
    video_path = str(tmp_path / "video.mkv")
    with open(video_path, "wb") as f:
        f.write(b"FAKE_VIDEO_CONTENT")

    # Mock duration = 120s
    with patch("bot.utils.screenshot_utils.get_video_metadata", return_value=(120.0, 1280, 720)):
        call_count = 0

        async def fake_extract(vpath, ts, out_jpg):
            nonlocal call_count
            call_count += 1
            # Simulate failure on the 4th primary timestamp
            # Primary timestamps are ~10.9, 21.8, 32.7, 43.6, ...
            if 43.0 <= ts <= 44.0:
                return False
            # Create a valid JPEG
            img = Image.new("RGB", (320, 180), color=(50, 50, 50))
            img.save(out_jpg, "JPEG")
            return True

        with patch("bot.utils.screenshot_utils._extract_frame", side_effect=fake_extract):
            results = await generate_screenshots(
                video_path=video_path,
                title="Episode 1",
                count=10,
                work_dir=str(tmp_path / "gallery"),
            )

    # All 10 screenshots should be obtained due to replacement
    assert len(results) == 10

    # Ensure strictly sorted by timestamp
    for i in range(1, len(results)):
        assert results[i][0] > results[i - 1][0]

    # No duplicate timestamps
    timestamps = [r[0] for r in results]
    assert len(timestamps) == len(set(timestamps))

    cleanup_screenshots(results, folder=str(tmp_path / "gallery"))


@pytest.mark.asyncio
async def test_generate_screenshots_bounded_exit_on_persistent_failure(tmp_path):
    """
    Verify that if frame extraction persistently fails, generate_screenshots
    exits cleanly after bounded attempts and does NOT enter an infinite loop.
    """
    video_path = str(tmp_path / "video.mkv")
    with open(video_path, "wb") as f:
        f.write(b"FAKE_VIDEO_CONTENT")

    with patch("bot.utils.screenshot_utils.get_video_metadata", return_value=(120.0, 1280, 720)):
        # Simulate all extraction attempts failing
        with patch("bot.utils.screenshot_utils._extract_frame", return_value=False):
            results = await generate_screenshots(
                video_path=video_path,
                count=10,
                work_dir=str(tmp_path / "gallery"),
            )

    assert results == []


@pytest.mark.asyncio
async def test_upload_screenshot_gallery_media_group_structure(tmp_path):
    """
    Verify that upload_screenshot_gallery constructs exactly 10 InputMediaPhoto items,
    orders them chronologically, places caption only on first photo, and cleans up.
    """
    screenshot_items = []
    for i in range(10):
        p = str(tmp_path / f"frame_{i}.jpg")
        with open(p, "wb") as f:
            f.write(b"FAKE_JPEG_BYTES")
        screenshot_items.append((float(i * 10), p))

    # Pass in unsorted order to verify explicit sorting
    unsorted_items = list(reversed(screenshot_items))

    mock_send = AsyncMock(return_value=[MagicMock() for _ in range(10)])

    with patch("bot.workers.uploaders.gallery.pyro.send_media_group", mock_send):
        result = await upload_screenshot_gallery(
            chat_id=12345,
            screenshot_items=unsorted_items,
            reply_to_message_id=999,
            title="Anime Episode 01",
        )

    assert result is not None
    mock_send.assert_called_once()
    call_kwargs = mock_send.call_args[1]
    media = call_kwargs["media"]
    assert len(media) == 10

    # First photo has caption, remaining 9 have None
    assert "📸 Screenshots — `Anime Episode 01`" in media[0].caption
    for item in media[1:]:
        assert item.caption is None

    # Chronological ordering guaranteed
    for idx in range(10):
        assert media[idx].media == str(tmp_path / f"frame_{idx}.jpg")

    # Verify all temporary files were cleaned up
    for _, p in screenshot_items:
        assert not os.path.exists(p)


@pytest.mark.asyncio
async def test_upload_screenshot_gallery_floodwait_retry_ownership(tmp_path):
    """
    Verify that FloodWait retries are owned and handled by tg_gate without
    nested retry multiplication or infinite loops.
    """
    p = str(tmp_path / "frame_0.jpg")
    with open(p, "wb") as f:
        f.write(b"FAKE_JPEG")
    second = tmp_path / "frame_1.jpg"
    second.write_bytes(b"FAKE_JPEG")
    items = [(10.0, p), (20.0, str(second))]

    fw = FloodWait(value=0)
    mock_send = AsyncMock(side_effect=[fw, [MagicMock(), MagicMock()]])

    with patch("bot.workers.uploaders.gallery.pyro.send_media_group", mock_send),          patch("asyncio.sleep", new_callable=AsyncMock):

        result = await upload_screenshot_gallery(
            chat_id=12345,
            screenshot_items=items,
            title="Test",
        )

    assert result is not None
    # Exactly 2 calls: 1 initial + 1 retry by tg_gate (no multiplication)
    assert mock_send.call_count == 2


@pytest.mark.asyncio
async def test_upload_screenshot_gallery_failure_isolation(tmp_path):
    """
    Verify that if the gallery upload fails (e.g. permanent BadRequest),
    upload_screenshot_gallery returns None without raising an uncaught exception,
    and cleans up temporary files.
    """
    p = str(tmp_path / "frame_0.jpg")
    with open(p, "wb") as f:
        f.write(b"FAKE_JPEG")
    items = [(10.0, p)]

    mock_send = AsyncMock(side_effect=BadRequest("MEDIA_INVALID"))

    with (
        patch("bot.workers.uploaders.gallery.get_hd_photo_mode", return_value="hd"),
        patch("bot.workers.uploaders.gallery.pyro.send_photo", mock_send),
    ):
        result = await upload_screenshot_gallery(
            chat_id=12345,
            screenshot_items=items,
            title="Test",
        )

    # Returns None gracefully without crashing
    mock_send.assert_awaited_once()
    assert result is None
    # Temporary file cleaned up
    assert not os.path.exists(p)
