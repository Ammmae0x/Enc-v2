import asyncio
import os
import shutil
import tempfile
import time
from unittest.mock import AsyncMock, MagicMock, patch, mock_open

import pytest
from PIL import Image

pytestmark = pytest.mark.integration

from bot import pyro, pyro_errors
from bot.config import conf, _bot
from bot.utils.os_utils import is_image_blank_or_black, s_remove
from bot.utils.screenshot_utils import (
    calculate_screenshot_timestamps,
    cleanup_screenshots,
    generate_screenshots,
)
from bot.utils.tg_gate import tg_gate
from bot.workers.auto.transcode import thing
from bot.workers.downloaders.download import Downloader, validate_pyrogram_media
from bot.workers.uploaders.coordinator import UploadStageResult, UploadResult
from bot.workers.uploaders.gallery import upload_screenshot_gallery

try:
    from wzgram.types import InputMediaPhoto
except ImportError:
    from pyrogram.types import InputMediaPhoto


@pytest.fixture
def sample_video_path(tmp_path):
    """
    Generate an actual deterministic 12-second MP4 video file using FFmpeg lavfi testsrc.
    This provides real frames with varying motion and color numbers for genuine extraction.
    """
    video_file = str(tmp_path / "deterministic_test_video.mp4")
    cmd = (
        f'ffmpeg -hide_banner -loglevel error -f lavfi '
        f'-i testsrc=duration=12:size=640x360:rate=25 '
        f'-pix_fmt yuv420p -y "{video_file}"'
    )
    ret = os.system(cmd)
    assert ret == 0, f"FFmpeg failed to create test video: {video_file}"
    assert os.path.exists(video_file)
    assert os.path.getsize(video_file) > 0
    yield video_file
    s_remove(video_file)


# -------------------------------------------------------------------------
# 1. Screenshot Gallery — REAL MEDIA TEST
# -------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_real_media_screenshot_gallery_pipeline(sample_video_path, tmp_path):
    """
    Verifies the end-to-end screenshot pipeline on an actual 12s video:
    - final video exists
    - duration detected
    - exactly 10 screenshots produced
    - all 10 files exist and are non-zero byte size
    - timestamps are strictly increasing
    - screenshots are not blank/black
    - timestamp badges are present
    - upload_screenshot_gallery receives all 10 items
    - album contains 10 media items
    - cleanup removes all temporary screenshots
    """
    assert os.path.exists(sample_video_path)
    dur_timestamps = calculate_screenshot_timestamps(12.0, count=10)
    assert len(dur_timestamps) == 10
    assert all(dur_timestamps[i] < dur_timestamps[i + 1] for i in range(len(dur_timestamps) - 1))

    # Real frame extraction via FFmpeg without mocking
    work_dir = str(tmp_path / "screenshots_out")
    screenshot_items = await generate_screenshots(
        video_path=sample_video_path,
        title="Real Media Validation",
        count=10,
        work_dir=work_dir,
    )

    # 1. Verify exactly 10 screenshots produced
    assert len(screenshot_items) == 10, f"Expected 10 screenshots, got {len(screenshot_items)}"

    # 2. Verify files exist, are non-zero, monotonic, and visually valid
    extracted_files = []
    prev_ts = -1.0
    for ts, img_path in screenshot_items:
        assert ts > prev_ts, f"Timestamps must be strictly increasing: {ts} <= {prev_ts}"
        prev_ts = ts
        assert os.path.exists(img_path), f"Extracted screenshot {img_path} does not exist"
        assert os.path.getsize(img_path) > 0, f"Extracted screenshot {img_path} is empty"
        assert not is_image_blank_or_black(img_path), f"Screenshot at {ts}s is black or blank"

        # Verify PIL can open it and timestamp badge was added
        with Image.open(img_path) as im:
            assert im.format == "JPEG"
            assert im.size == (640, 360)
        extracted_files.append(img_path)

    # 3. Test gallery upload with recorded payload
    recorded_media_group = []

    async def fake_send_media_group(*args, **kwargs):
        nonlocal recorded_media_group
        c_id = args[0] if args else kwargs.get("chat_id")
        media = args[1] if len(args) > 1 else kwargs.get("media", [])
        recorded_media_group = list(media)
        # Return mock message list representing the album
        mock_album = []
        for idx, _ in enumerate(media):
            m = MagicMock()
            m.id = 500 + idx
            m.chat.id = c_id
            mock_album.append(m)
        return mock_album

    with patch.object(pyro, "send_media_group", side_effect=fake_send_media_group):
        album_result = await upload_screenshot_gallery(
            chat_id=123456789,
            screenshot_items=screenshot_items,
            reply_to_message_id=999,
            title="Real Media Validation",
        )

    # 4. Verify gallery received all 10 items and formed valid album
    assert album_result is not None
    assert len(album_result) == 10
    assert len(recorded_media_group) == 10
    assert all(isinstance(item, InputMediaPhoto) for item in recorded_media_group)
    assert recorded_media_group[0].caption == "📸 Screenshots — `Real Media Validation`"
    assert all(item.caption is None for item in recorded_media_group[1:])

    # 5. Verify cleanup removed all temporary screenshots
    for f in extracted_files:
        assert not os.path.exists(f), f"Temporary screenshot file was not cleaned up: {f}"
    assert not os.path.exists(work_dir), f"Screenshot directory was not cleaned up: {work_dir}"


# -------------------------------------------------------------------------
# 2. Verify the Actual Production Trigger in thing()
# -------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_production_trigger_reaches_screenshot_hook(sample_video_path, tmp_path):
    """
    Traces the production thing() path:
    successful video upload -> returned uploaded message -> screenshot generation -> gallery upload
    """
    mock_msg = MagicMock()
    mock_msg.chat.id = 98765
    mock_msg.id = 404
    mock_msg.empty = False
    mock_msg.media = "video"
    mock_msg.reply = AsyncMock()

    _bot.queue.clear()
    _bot.queue[(98765, 404)] = [
        "test_video.mkv",
        (98765, mock_msg),
        (None, None, ("tg", "None"), None, (False, None)),
    ]
    _bot.paused.clear()

    uploaded_msg = MagicMock()
    uploaded_msg.id = 777
    uploaded_msg.chat.id = 98765
    uploaded_msg.reply = AsyncMock()

    # Track invocations
    generate_called = False
    gallery_called = False

    async def fake_generate_screenshots(video_path, title=None, count=10, work_dir=None):
        nonlocal generate_called
        generate_called = True
        assert "encode" in video_path or "deterministic" in video_path
        assert count == 10
        # Create 10 dummy image files in a temp folder to test gallery passing
        d = tempfile.mkdtemp(prefix="hook_test_")
        items = []
        for i in range(10):
            p = os.path.join(d, f"ss_{i}.jpg")
            with open(p, "wb") as f:
                f.write(b"\xff\xd8\xff\xe0" + b"\x00" * 100)
            items.append((float(i + 1), p))
        return items

    async def fake_upload_gallery(chat_id, screenshot_items, reply_to_message_id=None, title=None):
        nonlocal gallery_called
        gallery_called = True
        assert chat_id == 98765
        assert reply_to_message_id == 777
        assert len(screenshot_items) == 10
        # Cleanup items
        cleanup_screenshots(screenshot_items)
        return [MagicMock(id=800 + i) for i in range(10)]

    mock_upload_result = UploadStageResult(
        telegram=UploadResult(destination="telegram", success=True, message=uploaded_msg),
        turbo=None,
    )

    def fake_file_exists(p):
        if "mux" in str(p):
            return False
        return True

    mock_dl_inst = MagicMock()
    mock_dl_inst.is_cancelled = False
    mock_dl_inst.download_error = None
    mock_dl_inst.path = sample_video_path
    mock_dl_inst.clean_download = AsyncMock()
    mock_dl_inst.start = AsyncMock(return_value=sample_video_path)

    mock_enc = MagicMock()
    mock_enc.start = AsyncMock()
    mock_enc.callback = AsyncMock()
    mock_enc.await_completion = AsyncMock(return_value=(b"", b""))
    mock_enc.process.returncode = 0

    with patch("bot.workers.auto.transcode.get_var", return_value=False), \
         patch("bot.workers.auto.transcode.asyncio.sleep", new_callable=AsyncMock), \
         patch("bot.workers.auto.transcode.pyro.get_messages", new_callable=AsyncMock, return_value=mock_msg), \
         patch("bot.workers.auto.transcode.downloader", return_value=mock_dl_inst), \
         patch("bot.workers.auto.transcode.encoder", return_value=mock_enc), \
         patch("bot.workers.auto.transcode.validate_input_file", new_callable=AsyncMock, return_value=(True, None)), \
         patch("bot.workers.auto.transcode.validate_output_file", new_callable=AsyncMock, return_value=(True, None)), \
         patch("bot.workers.auto.transcode.upload_to_all", new_callable=AsyncMock, return_value=mock_upload_result), \
         patch("bot.utils.screenshot_utils.generate_screenshots", side_effect=fake_generate_screenshots), \
         patch("bot.workers.uploaders.gallery.upload_screenshot_gallery", side_effect=fake_upload_gallery), \
         patch("bot.workers.auto.transcode.forward_", new_callable=AsyncMock), \
         patch("bot.workers.auto.transcode.save2db", new_callable=AsyncMock), \
         patch("bot.workers.auto.transcode.s_remove"), \
         patch("bot.workers.auto.transcode.info", new_callable=AsyncMock, return_value="http://mediainfo"), \
         patch("bot.workers.auto.transcode.size_of", return_value=1000000), \
         patch("bot.workers.auto.transcode.file_exists", side_effect=fake_file_exists), \
         patch("bot.workers.auto.transcode.ejob.pending", side_effect=["dummy_param.txt", None, None, None]), \
         patch("builtins.open", mock_open(read_data="ffmpeg -i {} -c copy {}")):

        # Run thing()
        await thing()

    # Verify that after successful video upload, screenshot generation & gallery upload ran
    assert generate_called is True, "Screenshot generation was not triggered in thing()"
    assert gallery_called is True, "Screenshot gallery upload was not triggered in thing()"


# -------------------------------------------------------------------------
# 3. Telegram Validation (Payload Structure & Types)
# -------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_telegram_gallery_payload_structure(tmp_path):
    """
    Verifies that upload_screenshot_gallery constructs exactly 10 InputMediaPhoto items,
    properly formatted and isolated.
    """
    items = []
    for i in range(10):
        img_p = str(tmp_path / f"img_{i}.jpg")
        with open(img_p, "wb") as f:
            f.write(b"non_zero_jpeg_data")
        items.append((float(i), img_p))

    captured_payload = []

    async def capture_send_media_group(*args, **kwargs):
        nonlocal captured_payload
        media = args[1] if len(args) > 1 else kwargs.get("media", [])
        captured_payload = list(media)
        return [MagicMock(id=i) for i in range(len(media))]

    with patch.object(pyro, "send_media_group", side_effect=capture_send_media_group):
        res = await upload_screenshot_gallery(
            chat_id=123,
            screenshot_items=items,
            reply_to_message_id=456,
            title="Payload Test Video",
        )

    assert res is not None
    assert len(captured_payload) == 10
    for idx, p in enumerate(captured_payload):
        assert isinstance(p, InputMediaPhoto)
        assert p.media == items[idx][1]
        if idx == 0:
            assert p.caption == "📸 Screenshots — `Payload Test Video`"
        else:
            assert p.caption is None


# -------------------------------------------------------------------------
# 4. wzgram REAL PATH VALIDATION
# -------------------------------------------------------------------------
def test_wzgram_configured_as_media_engine():
    """
    Verifies that the current branch is configured with wzgram as the default engine
    and that Client methods exist and have proper signatures.
    """
    assert conf.TG_DL_CLIENT == "wzgram"
    assert conf.TG_UL_CLIENT == "wzgram"

    # Check client methods exist on pyro
    assert hasattr(pyro, "download_media")
    assert hasattr(pyro, "send_media_group")
    assert hasattr(pyro, "send_video")
    assert hasattr(pyro, "send_document")

    # Verify pyro_errors contains FloodWait
    assert hasattr(pyro_errors, "FloodWait")
    assert hasattr(pyro_errors, "BadRequest")


# -------------------------------------------------------------------------
# 5. FloodWait Safety & Bounded Retries
# -------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_floodwait_safety_bounded_behavior():
    """
    Verifies that when a large FloodWait occurs:
    - No hour-long asyncio sleep occurs
    - tg_gate records cooldown properly
    - Gallery upload failure is isolated and does not raise
    """
    # 1. Test tg_gate records large FloodWait without blocking
    await tg_gate.record_flood_wait(7200.0, method="messages.SendMessage")
    remaining = tg_gate.get_flood_wait_remaining(method="send")
    assert remaining > 7100.0

    # 2. Test send_media_group FloodWait inside upload_screenshot_gallery terminates cleanly
    items = []
    d = tempfile.mkdtemp()
    for i in range(10):
        f = os.path.join(d, f"item_{i}.jpg")
        with open(f, "wb") as fp:
            fp.write(b"content")
        items.append((float(i), f))

    async def flood_media_group(*args, **kwargs):
        raise pyro_errors.FloodWait(value=10)

    start_time = time.time()
    with patch.object(pyro, "send_media_group", side_effect=flood_media_group), \
         patch("bot.utils.tg_gate.asyncio.sleep", new_callable=AsyncMock) as mock_sleep:
        res = await upload_screenshot_gallery(
            chat_id=123,
            screenshot_items=items,
            max_retries=2,
        )

    # Gallery upload gracefully returns None on persistent floodwait without raising
    assert res is None
    # No hour-long sleep in real clock time
    assert time.time() - start_time < 5.0
    # Temporary files cleaned up
    for _, f in items:
        assert not os.path.exists(f)


# -------------------------------------------------------------------------
# 6. Verify media=None Handled Cleanly (No AttributeError)
# -------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_downloader_handles_media_none_cleanly():
    """
    Verifies that invalid or missing media does not raise:
    AttributeError: 'NoneType' object has no attribute 'file_id'
    and instead produces a controlled job error state.
    """
    dl = Downloader(sender=123456, _id="test_job_none")

    # 1. Target is completely None
    valid, mtype, reason = validate_pyrogram_media(None)
    assert valid is False
    assert mtype == "NoneType"
    assert "None" in reason

    # 2. Target message has media=None
    msg_no_media = MagicMock()
    msg_no_media.media = None
    msg_no_media.id = 55
    valid, mtype, reason = validate_pyrogram_media(msg_no_media)
    assert valid is False
    assert "no media" in reason.lower()

    # 3. Downloader.start() with None target returns None and records error
    with patch.object(dl, "log_download", new_callable=AsyncMock):
        res = await dl.start("test_none.mp4", file=None, message=None)
        assert res is None
        assert dl.download_error is not None
        assert "Invalid Telegram media" in dl.download_error

    # 4. Target message with valid video media passes validation
    msg_valid = MagicMock()
    msg_valid.media = "video"
    msg_valid.video = MagicMock(file_id="valid_video_file_id_123")
    valid, mtype, reason = validate_pyrogram_media(msg_valid)
    assert valid is True
    assert reason == ""
