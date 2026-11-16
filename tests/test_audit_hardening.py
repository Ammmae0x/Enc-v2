import asyncio
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pyrogram.errors import FloodWait

from bot.config import _bot, conf
from bot.utils.bot_utils import decode, post_to_tgph
from bot.utils.queue_utils import get_queue_msg
from bot.utils.tg_gate import tg_gate
from bot.workers.downloaders.dl_helpers import (
    _last_progress_edit,
    progress_for_pyrogram as helper_progress,
)
import bot.workers.downloaders.dl_helpers as dl_helpers_mod
from bot.workers.downloaders.download import Downloader
from bot.workers.encoders.encode import Encoder
from bot.workers.handlers.queue import pencode
from bot.workers.uploaders.upload import Uploader


# ============================================================================
# PLAN-01: Video Upload FloodWait Handling and Retry
# ============================================================================

@pytest.mark.asyncio
async def test_uploader_upload_video_floodwait_retry_success():
    uploader = Uploader(sender=123, _id="test_up_vid:1")
    uploader.max_retries = 3

    message = MagicMock()
    reply = MagicMock()
    reply.edit = AsyncMock()

    sent_video = MagicMock()
    # First attempt raises FloodWait(1), second attempt succeeds
    fw_err = FloodWait(value=1)
    message.reply_video = AsyncMock(side_effect=[fw_err, sent_video])

    with patch("bot.workers.uploaders.upload.get_video_metadata", new_callable=AsyncMock, return_value=(100, 1920, 1080)), \
         patch("bot.workers.uploaders.upload.prepare_thumbnail", new_callable=AsyncMock, return_value="thumb.jpg"), \
         patch("bot.workers.uploaders.upload.tele.action"), \
         patch("bot.workers.uploaders.upload.tg_gate.record_flood_wait", new_callable=AsyncMock) as mock_record_fw, \
         patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep, \
         patch("bot.workers.uploaders.upload.decode"):

        result = await uploader.upload_video(
            caption="test_caption",
            filepath="video.mp4",
            fm="Folder info",
            from_user_id=123,
            message=message,
            reply=reply,
            thum="thumb.jpg",
        )

    assert result is sent_video
    assert uploader.upload_error is None
    assert message.reply_video.call_count == 2
    # Verify original upload parameters are strictly preserved across retries
    call1_kwargs = message.reply_video.call_args_list[0].kwargs
    call2_kwargs = message.reply_video.call_args_list[1].kwargs
    assert call1_kwargs["video"] == call2_kwargs["video"] == "video.mp4"
    assert call1_kwargs["caption"] == call2_kwargs["caption"] == "test_caption"
    assert call1_kwargs["duration"] == call2_kwargs["duration"] == 100
    assert call1_kwargs["width"] == call2_kwargs["width"] == 1920
    assert call1_kwargs["height"] == call2_kwargs["height"] == 1080
    assert call1_kwargs["supports_streaming"] == call2_kwargs["supports_streaming"] is True
    mock_record_fw.assert_called_once_with(1, method="reply_video")
    mock_sleep.assert_called_once_with(2)


@pytest.mark.asyncio
async def test_uploader_upload_video_floodwait_max_retries_exceeded():
    uploader = Uploader(sender=123, _id="test_up_vid:2")
    uploader.max_retries = 2

    message = MagicMock()
    reply = MagicMock()
    reply.edit = AsyncMock()

    fw_err = FloodWait(value=1)
    message.reply_video = AsyncMock(side_effect=fw_err)

    with patch("bot.workers.uploaders.upload.get_video_metadata", new_callable=AsyncMock, return_value=(100, 1920, 1080)), \
         patch("bot.workers.uploaders.upload.prepare_thumbnail", new_callable=AsyncMock, return_value="thumb.jpg"), \
         patch("bot.workers.uploaders.upload.tele.action"), \
         patch("bot.workers.uploaders.upload.tg_gate.record_flood_wait", new_callable=AsyncMock) as mock_record_fw, \
         patch("asyncio.sleep", new_callable=AsyncMock), \
         patch("bot.workers.uploaders.upload.decode"):

        result = await uploader.upload_video(
            caption="test_caption",
            filepath="video.mp4",
            fm="Folder info",
            from_user_id=123,
            message=message,
            reply=reply,
            thum="thumb.jpg",
        )

    assert result is None
    assert uploader.upload_error is not None
    assert "FloodWait exceeded max retries" in uploader.upload_error
    assert message.reply_video.call_count == 2
    assert mock_record_fw.call_count == 2


# ============================================================================
# PLAN-02 & PLAN-07: Download Progress Gating, Recursion Elimination, Parsing Cache
# ============================================================================

@pytest.mark.asyncio
async def test_download_progress_for_aria2_gated_and_no_recursion():
    downloader = Downloader(sender=123, _id="test_aria2:1")
    downloader.file_name = "test_aria_file.mp4"

    mock_download = MagicMock()
    mock_download.live = mock_download
    mock_download.followed_by_ids = []
    mock_download.status = "active"
    mock_download.name = "test_aria_file.mp4"
    mock_download.is_torrent = False
    mock_download.total_length = 100000000
    mock_download.completed_length = 50000000
    mock_download.download_speed = 5000000
    mock_download.progress = 50.0

    mock_msg = MagicMock()
    mock_msg.photo = False

    fw_err = FloodWait(value=3)

    with patch("bot.workers.downloaders.download.parse_dl", new_callable=AsyncMock, return_value="Parsed Info") as mock_parse, \
         patch("bot.workers.downloaders.download.tg_gate.execute", new_callable=AsyncMock, side_effect=fw_err) as mock_gate_exec, \
         patch("bot.workers.downloaders.download.tg_gate.record_flood_wait", new_callable=AsyncMock) as mock_record_fw, \
         patch("asyncio.sleep", new_callable=AsyncMock):

        # Call progress_for_aria2 once
        result = await downloader.progress_for_aria2(
            download=mock_download,
            start=time.time() - 10,
            message=mock_msg,
            silent=False,
        )

    assert result is mock_download
    mock_gate_exec.assert_called_once()
    mock_record_fw.assert_called_once_with(3)
    # Cached parse_dl should be set
    assert downloader._cached_dl_info == "Parsed Info"


@pytest.mark.asyncio
async def test_download_progress_for_qbit_gated_and_no_recursion():
    downloader = Downloader(sender=123, _id="test_qbit:1")
    downloader.file_name = "test_qbit_file.mp4"
    downloader.time = time.time() - 10

    mock_tor_info = MagicMock()
    mock_tor_info.state = "downloading"
    mock_tor_info.size = 100000000
    mock_tor_info.completed = 50000000
    mock_tor_info.dlspeed = 5000000
    mock_tor_info.eta = 10

    downloader.qb = MagicMock()
    downloader.message = MagicMock()
    downloader.message.photo = False

    fw_err = FloodWait(value=2)

    with patch("bot.workers.downloaders.download.sync_to_async", new_callable=AsyncMock, return_value=[mock_tor_info]), \
         patch("bot.workers.downloaders.download.parse_dl", new_callable=AsyncMock, return_value="Qbit Info"), \
         patch("bot.workers.downloaders.download.tg_gate.execute", new_callable=AsyncMock, side_effect=fw_err) as mock_gate_exec, \
         patch("bot.workers.downloaders.download.tg_gate.record_flood_wait", new_callable=AsyncMock) as mock_record_fw, \
         patch("asyncio.sleep", new_callable=AsyncMock):

        result = await downloader.progress_for_qbit()

    assert result is mock_tor_info
    mock_gate_exec.assert_called_once()
    mock_record_fw.assert_called_once_with(2)
    assert downloader._cached_dl_info == "Qbit Info"


@pytest.mark.asyncio
async def test_downloader_parse_dl_cached_across_progress_ticks():
    downloader = Downloader(sender=123, _id="test_cache:1")
    downloader.file_name = "single_eval.mkv"

    mock_msg = MagicMock()
    mock_msg.photo = False

    with patch("bot.workers.downloaders.download.parse_dl", new_callable=AsyncMock, return_value="Unique Info") as mock_parse, \
         patch("bot.workers.downloaders.download.tg_gate.execute", new_callable=AsyncMock, return_value=mock_msg):

        # Call start to precompute
        with patch.object(downloader, "register"), \
             patch.object(downloader, "log_download", new_callable=AsyncMock), \
             patch("bot.workers.downloaders.download.pyro.download_media", new_callable=AsyncMock):
            await downloader.start("single_eval.mkv", None, message=mock_msg, e=mock_msg)

        assert mock_parse.call_count == 1
        assert downloader._cached_dl_info == "Unique Info"

        # Now simulate 3 progress ticks
        for i in range(1, 4):
            downloader._last_progress_edit = 0.0  # bypass time throttle for testing
            await downloader.progress_for_pyrogram(
                current=i * 1000,
                total=5000,
                app=MagicMock(),
                ud_type="Download",
                message=mock_msg,
                start=time.time() - 20,
            )

        # parse_dl must still have only been called once!
        assert mock_parse.call_count == 1


# ============================================================================
# PLAN-03: Remove Continuous Chat Action Polling During Encoding
# ============================================================================

@pytest.mark.asyncio
async def test_encoder_await_completion_no_recurring_chat_action():
    encoder = Encoder("test_encode_job")
    mock_proc = MagicMock()
    mock_proc.returncode = 0
    mock_proc.wait = AsyncMock()
    encoder.process = mock_proc
    encoder.client = MagicMock()
    encoder.client.action = MagicMock()
    encoder.event = MagicMock()
    encoder.event.chat_id = 12345

    with patch.object(encoder, "_read_stderr_stream", new_callable=AsyncMock):
        stdout, stderr = await encoder.await_completion()

    # client.action MUST NOT be invoked
    encoder.client.action.assert_not_called()
    mock_proc.wait.assert_called_once()


# ============================================================================
# PLAN-04: Cache Telethon get_me in Telegraph Post Generation
# ============================================================================

@pytest.mark.asyncio
async def test_post_to_tgph_uses_cached_me():
    mock_me = MagicMock()
    mock_me.first_name = "EncoderBot"
    mock_me.username = "encoder_bot"

    with patch("bot.utils.bot_utils.tgp_author", None), \
         patch("bot.utils.bot_utils.tgp_author_url", None), \
         patch("bot.utils.bot_utils.tg_gate.get_cached_me", new_callable=AsyncMock, return_value=mock_me) as mock_get_me, \
         patch("bot.utils.bot_utils.tele.get_me", new_callable=AsyncMock) as mock_tele_get_me, \
         patch("bot.utils.bot_utils.sync_to_async", new_callable=AsyncMock, return_value={"url": "https://telegra.ph/test"}):

        result = await post_to_tgph("Test Title", "Test Content")

    mock_get_me.assert_called_once()
    mock_tele_get_me.assert_not_called()
    assert result == {"url": "https://telegra.ph/test"}


# ============================================================================
# PLAN-05: Entity Caching for Queue Message Rendering
# ============================================================================

@pytest.mark.asyncio
async def test_queue_utils_get_queue_msg_uses_cached_user():
    _bot.queue.clear()
    # Item 0 is the active item; item 1 is the first queued item in page_items
    _bot.queue[(100, 200)] = [
        "running_file.mp4",
        (111222, None),
        ("720p", "none", ("tg", "None"), None, (False, None)),
    ]
    _bot.queue[(100, 201)] = [
        "queued_file.mp4",
        (998877, None),
        ("720p", "none", ("tg", "None"), None, (False, None)),
    ]

    mock_user = MagicMock()
    mock_user.id = 998877
    mock_user.first_name = "Alice"

    with patch("bot.utils.queue_utils.tg_gate.get_cached_user", new_callable=AsyncMock, return_value=mock_user) as mock_get_user, \
         patch("bot.utils.queue_utils.pyro.get_users", new_callable=AsyncMock) as mock_pyro_users:

        msg, buttons = await get_queue_msg()

    mock_get_user.assert_called_once()
    assert mock_get_user.call_args[0][1] == 998877
    mock_pyro_users.assert_not_called()
    assert "Alice" in msg
    _bot.queue.clear()


# ============================================================================
# PLAN-06: Atomic Queue Operations with queue_lock in pencode
# ============================================================================

@pytest.mark.asyncio
async def test_pencode_concurrent_duplicate_rejection():
    _bot.queue.clear()
    _bot.paused.clear()

    message1 = MagicMock()
    message1.chat.id = 12345
    message1.from_user.id = 12345
    message1.id = 101
    message1.document = None
    message1.video = MagicMock()
    message1.reply = AsyncMock()

    message2 = MagicMock()
    message2.chat.id = 12345
    message2.from_user.id = 12345
    message2.id = 102
    message2.document = None
    message2.video = MagicMock()
    reply_msg2 = MagicMock()
    reply_msg2.edit = AsyncMock()
    message2.reply = AsyncMock(return_value=reply_msg2)

    with patch("bot.workers.handlers.queue.user_is_allowed", return_value=True), \
         patch("bot.workers.handlers.queue.get_var", return_value=True), \
         patch("bot.workers.handlers.queue.get_filename", return_value="same_video.mp4"), \
         patch("bot.workers.handlers.queue.save2db", new_callable=AsyncMock), \
         patch("bot.workers.handlers.queue.add_multi", new_callable=AsyncMock):

        # Concurrently launch pencode for same file
        await asyncio.gather(pencode(message1), pencode(message2))

    # Exactly 1 item must be enqueued
    assert len(_bot.queue) == 1
    _bot.queue.clear()


# ============================================================================
# PLAN-08: Throttling and Reentrancy Guard in dl_helpers.progress_for_pyrogram
# ============================================================================

@pytest.mark.asyncio
async def test_dl_helpers_progress_throttled_and_gated():
    dl_helpers_mod._last_progress_edit = 0.0
    dl_helpers_mod._progress_editing = False

    mock_msg = MagicMock()
    mock_msg.photo = False

    with patch("bot.workers.downloaders.dl_helpers.tg_gate.execute", new_callable=AsyncMock) as mock_exec, \
         patch("bot.workers.downloaders.dl_helpers.os.path.exists", return_value=False):

        start_time = time.time()
        # Fire 5 rapid progress calls in same timestamp window
        for i in range(1, 6):
            await helper_progress(
                current=i * 100,
                total=10000,
                bot=MagicMock(),
                ud_type="Download",
                message=mock_msg,
                start=start_time,
            )

        # Only the first progress call should have executed edit_text (subsequent ones throttled)
        assert mock_exec.call_count == 1

        # A call with current == total must bypass 8s throttle and trigger completion edit
        await helper_progress(
            current=10000,
            total=10000,
            bot=MagicMock(),
            ud_type="Download",
            message=mock_msg,
            start=start_time,
        )
        assert mock_exec.call_count == 2


@pytest.mark.asyncio
async def test_downloader_parse_dl_invalidated_on_filename_change():
    """Verify that when Downloader's filename changes (e.g. from URI to resolved file), cache refreshes."""
    downloader = Downloader(sender=123, _id="test_inval:1")
    downloader.file_name = "initial_magnet_string"

    parse_call_args = []
    async def mock_parse_dl(name):
        parse_call_args.append(name)
        return f"Parsed: {name}"

    with patch("bot.workers.downloaders.download.parse_dl", side_effect=mock_parse_dl):
        # 1. Fetch info for initial file
        info1 = await downloader.get_dl_info()
        assert info1 == "Parsed: initial_magnet_string"
        assert len(parse_call_args) == 1

        # 2. Re-fetch without filename change -> uses cache
        info1_cached = await downloader.get_dl_info()
        assert info1_cached == info1
        assert len(parse_call_args) == 1

        # 3. Filename updates to actual torrent video file
        downloader.file_name = "Episode.01.1080p.mkv"
        info2 = await downloader.get_dl_info()
        assert info2 == "Parsed: Episode.01.1080p.mkv"
        assert len(parse_call_args) == 2

        # 4. Subsequent fetch for new filename also uses cache
        info2_cached = await downloader.get_dl_info()
        assert info2_cached == info2
        assert len(parse_call_args) == 2


def test_decode_pop_missing_key_safe():
    """Verify that decode(key, pop=True) returns None safely without raising KeyError."""
    assert decode("nonexistent_key_xyz_123", pop=True) is None
    assert decode(999999999, pop=True) is None


@pytest.mark.asyncio
async def test_queue_utils_get_queue_msg_concurrent_gather():
    """Verify that get_queue_msg resolves multiple users concurrently without error."""
    _bot.queue.clear()
    _bot.queue[(100, 199)] = [
        "active_file.mp4",
        (999, None),
        ("720p", "none", ("tg", "None"), None, (False, None)),
    ]
    _bot.queue[(100, 200)] = [
        "file1.mp4",
        (1001, None),
        ("720p", "none", ("tg", "None"), None, (False, None)),
    ]
    _bot.queue[(100, 201)] = [
        "file2.mp4",
        (1002, None),
        ("720p", "none", ("tg", "None"), None, (False, None)),
    ]

    mock_u1 = MagicMock(id=1001, first_name="UserOne")
    mock_u2 = MagicMock(id=1002, first_name="UserTwo")
    user_lookup = {1001: mock_u1, 1002: mock_u2}

    async def mock_get_cached_user(client, uid):
        return user_lookup.get(uid)

    with patch("bot.utils.queue_utils.tg_gate.get_cached_user", side_effect=mock_get_cached_user):
        msg, buttons = await get_queue_msg()

    assert "UserOne" in msg
    assert "UserTwo" in msg
    _bot.queue.clear()


@pytest.mark.asyncio
async def test_dl_helpers_progress_independent_per_message_throttling():
    """Verify that two concurrent downloads with different messages have independent throttle timers."""
    dl_helpers_mod._last_message_edits.clear()
    dl_helpers_mod._editing_messages.clear()

    msg1 = MagicMock(id=1001, photo=False)
    msg2 = MagicMock(id=1002, photo=False)

    with patch("bot.workers.downloaders.dl_helpers.tg_gate.execute", new_callable=AsyncMock) as mock_exec, \
         patch("bot.workers.downloaders.dl_helpers.os.path.exists", return_value=False):

        start = time.time()
        # Tick for msg1
        await helper_progress(100, 1000, MagicMock(), "Down1", msg1, start)
        assert mock_exec.call_count == 1

        # Immediate tick for msg2 must NOT be blocked by msg1's timer
        await helper_progress(100, 1000, MagicMock(), "Down2", msg2, start)
        assert mock_exec.call_count == 2

        # Second rapid tick for msg1 must be throttled
        await helper_progress(200, 1000, MagicMock(), "Down1", msg1, start)
        assert mock_exec.call_count == 2


@pytest.mark.asyncio
async def test_download_progress_null_message_safe():
    """Verify that progress_for_aria2 and progress_for_qbit handle null message safely."""
    downloader = Downloader(sender=123, _id="test_null:1")
    downloader.file_name = "sample.mp4"
    downloader.message = None

    mock_download = MagicMock()
    mock_download.live = mock_download
    mock_download.followed_by_ids = []
    mock_download.status = "active"
    mock_download.name = "sample.mp4"
    mock_download.is_torrent = False
    mock_download.total_length = 1000
    mock_download.completed_length = 500
    mock_download.download_speed = 100
    mock_download.progress = 50.0

    # With message=None in progress_for_aria2, should sleep and return download without raising
    with patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep:
        res = await downloader.progress_for_aria2(mock_download, time.time() - 5, message=None, silent=False)
        assert res is mock_download
        mock_sleep.assert_called_with(10)

    # With self.message=None in progress_for_qbit, should sleep and return download without raising
    downloader.qb = MagicMock()
    mock_tor = MagicMock(state="downloading", size=1000, completed=500, dlspeed=100, eta=5)
    with patch("bot.workers.downloaders.download.sync_to_async", new_callable=AsyncMock, return_value=[mock_tor]), \
         patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep2:
        res2 = await downloader.progress_for_qbit()
        assert res2 is mock_tor
        mock_sleep2.assert_called_with(10)


# ============================================================================
# Final Review Hardening: Iterative Retries, HOL Prevention & Connection Reset
# ============================================================================

@pytest.mark.asyncio
async def test_uploader_upload_video_iterative_not_recursive():
    """Verify upload_video uses an iterative while loop and does not call self.upload_video recursively."""
    uploader = Uploader(sender=123, _id="test_iter:1")
    uploader.max_retries = 3

    message = MagicMock()
    reply = MagicMock()
    reply.edit = AsyncMock()

    sent_video = MagicMock()
    fw_err = FloodWait(value=1)
    message.reply_video = AsyncMock(side_effect=[fw_err, sent_video])

    import inspect
    stack_depths = []

    original_reply_video = message.reply_video
    async def track_depth(*args, **kwargs):
        # Count frames of upload_video in current call stack
        current_frame = inspect.currentframe()
        depth = 0
        while current_frame:
            if current_frame.f_code.co_name == "upload_video":
                depth += 1
            current_frame = current_frame.f_back
        stack_depths.append(depth)
        return await original_reply_video(*args, **kwargs)

    message.reply_video = AsyncMock(side_effect=track_depth)

    with patch("bot.workers.uploaders.upload.get_video_metadata", new_callable=AsyncMock, return_value=(100, 1920, 1080)), \
         patch("bot.workers.uploaders.upload.prepare_thumbnail", new_callable=AsyncMock, return_value="thumb.jpg"), \
         patch("bot.workers.uploaders.upload.tele.action"), \
         patch("bot.workers.uploaders.upload.tg_gate.record_flood_wait", new_callable=AsyncMock), \
         patch("asyncio.sleep", new_callable=AsyncMock), \
         patch("bot.workers.uploaders.upload.decode"):

        result = await uploader.upload_video(
            caption="test_caption",
            filepath="video.mp4",
            fm="Folder info",
            from_user_id=123,
            message=message,
            reply=reply,
            thum="thumb.jpg",
        )

    assert result is sent_video
    # Stack depth of upload_video must remain exactly 1 for all attempts (iterative, not recursive!)
    assert len(stack_depths) == 2
    assert all(d == 1 for d in stack_depths)


@pytest.mark.asyncio
async def test_uploader_upload_video_connection_reset_never_success():
    """Verify that ConnectionResetError causes upload_video to fail safely and return None."""
    uploader = Uploader(sender=123, _id="test_conn_reset:1")
    uploader.max_retries = 3

    message = MagicMock()
    reply = MagicMock()
    reply.edit = AsyncMock()
    message.reply_video = AsyncMock(side_effect=ConnectionResetError("Connection reset by peer"))

    with patch("bot.workers.uploaders.upload.get_video_metadata", new_callable=AsyncMock, return_value=(100, 1920, 1080)), \
         patch("bot.workers.uploaders.upload.prepare_thumbnail", new_callable=AsyncMock, return_value="thumb.jpg"), \
         patch("bot.workers.uploaders.upload.tele.action"), \
         patch("bot.workers.uploaders.upload.decode"):

        result = await uploader.upload_video(
            caption="test_caption",
            filepath="video.mp4",
            fm="Folder info",
            from_user_id=123,
            message=message,
            reply=reply,
            thum="thumb.jpg",
        )

    assert result is None
    assert uploader.upload_error is not None
    assert "ConnectionResetError" in uploader.upload_error or "Connection reset by peer" in uploader.upload_error


@pytest.mark.asyncio
async def test_uploader_start_document_iterative_and_connection_reset():
    """Verify start() document upload branch is iterative and handles ConnectionResetError safely."""
    uploader = Uploader(sender=123, _id="test_doc_iter:1")
    uploader.max_retries = 2
    uploader.force_up_as_files = True

    message = MagicMock()
    reply = MagicMock()
    reply.edit = AsyncMock()
    message.reply_document = AsyncMock(side_effect=ConnectionResetError("Socket disconnected"))

    with patch("bot.workers.uploaders.upload.prepare_thumbnail", new_callable=AsyncMock, return_value="thumb.jpg"), \
         patch("bot.workers.uploaders.upload.tele.action"), \
         patch("bot.workers.uploaders.upload.file_exists", return_value=True), \
         patch("bot.workers.uploaders.upload.decode"):

        result = await uploader.start(
            from_user_id=123,
            filepath="sample.txt",
            reply=reply,
            thum="thumb.jpg",
            caption="cap",
            message=message,
        )

    assert result is None
    assert "ConnectionResetError" in uploader.upload_error or "Socket disconnected" in uploader.upload_error


@pytest.mark.asyncio
async def test_tg_gate_execute_media_group_does_not_block_control_plane():
    """
    Verify that an album upload executing via execute_media_group occupies only the
    media group semaphore, allowing ordinary control-plane calls to proceed immediately.
    """
    from bot.utils.tg_gate import TelegramGate
    gate = TelegramGate(max_concurrent=1)

    media_running = asyncio.Event()
    release_media = asyncio.Event()
    control_completed = False

    async def slow_media_group_upload():
        media_running.set()
        await release_media.wait()
        return ["msg1", "msg2"]

    async def quick_control_plane_call():
        nonlocal control_completed
        await media_running.wait()
        # This call must NOT wait for release_media, because it uses the control semaphore!
        res = await gate.execute(AsyncMock(return_value="control_done"))
        control_completed = True
        return res

    media_task = asyncio.create_task(gate.execute_media_group(slow_media_group_upload))
    control_task = asyncio.create_task(quick_control_plane_call())

    # Give control task time to execute while media group upload is stalled
    await asyncio.sleep(0.05)
    assert control_completed is True
    control_result = await control_task
    assert control_result == "control_done"

    # Now release media group upload
    release_media.set()
    media_result = await media_task
    assert media_result == ["msg1", "msg2"]


@pytest.mark.asyncio
async def test_uploader_start_document_floodwait_retry_success():
    """Verify start() document upload branch retries iteratively on FloodWait and succeeds."""
    uploader = Uploader(sender=123, _id="test_doc_fw:1")
    uploader.max_retries = 3
    uploader.force_up_as_files = True

    message = MagicMock()
    reply = MagicMock()
    reply.edit = AsyncMock()

    sent_doc = MagicMock()
    fw_err = FloodWait(value=2)
    message.reply_document = AsyncMock(side_effect=[fw_err, sent_doc])

    with patch("bot.workers.uploaders.upload.prepare_thumbnail", new_callable=AsyncMock, return_value="thumb.jpg"), \
         patch("bot.workers.uploaders.upload.tele.action"), \
         patch("bot.workers.uploaders.upload.file_exists", return_value=True), \
         patch("bot.workers.uploaders.upload.tg_gate.record_flood_wait", new_callable=AsyncMock) as mock_record_fw, \
         patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep, \
         patch("bot.workers.uploaders.upload.decode"):

        result = await uploader.start(
            from_user_id=123,
            filepath="sample.txt",
            reply=reply,
            thum="thumb.jpg",
            caption="doc_caption",
            message=message,
        )

    assert result is sent_doc
    assert uploader.upload_error is None
    assert message.reply_document.call_count == 2
    mock_record_fw.assert_called_once_with(2, method="reply_document")
    mock_sleep.assert_called_once_with(3)


@pytest.mark.asyncio
async def test_uploader_upload_video_multi_step_floodwait_recovery():
    """Verify upload_video handles multiple FloodWaits before succeeding within max_retries."""
    uploader = Uploader(sender=123, _id="test_multi_fw:1")
    uploader.max_retries = 3

    message = MagicMock()
    reply = MagicMock()
    reply.edit = AsyncMock()

    sent_video = MagicMock()
    message.reply_video = AsyncMock(side_effect=[FloodWait(value=1), FloodWait(value=2), sent_video])

    with patch("bot.workers.uploaders.upload.get_video_metadata", new_callable=AsyncMock, return_value=(100, 1920, 1080)), \
         patch("bot.workers.uploaders.upload.prepare_thumbnail", new_callable=AsyncMock, return_value="thumb.jpg"), \
         patch("bot.workers.uploaders.upload.tele.action"), \
         patch("bot.workers.uploaders.upload.tg_gate.record_flood_wait", new_callable=AsyncMock) as mock_record_fw, \
         patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep, \
         patch("bot.workers.uploaders.upload.decode"):

        result = await uploader.upload_video(
            caption="test_caption",
            filepath="video.mp4",
            fm="Folder info",
            from_user_id=123,
            message=message,
            reply=reply,
            thum="thumb.jpg",
        )

    assert result is sent_video
    assert uploader.upload_error is None
    assert message.reply_video.call_count == 3
    assert mock_record_fw.call_count == 2
    assert mock_sleep.call_count == 2
    mock_sleep.assert_any_call(2)
    mock_sleep.assert_any_call(3)


@pytest.mark.asyncio
async def test_uploader_upload_video_max_retries_one_bounded():
    """Verify upload_video with max_retries=1 terminates immediately on first FloodWait without retrying."""
    uploader = Uploader(sender=123, _id="test_one_retry:1")
    uploader.max_retries = 1

    message = MagicMock()
    reply = MagicMock()
    reply.edit = AsyncMock()
    message.reply_video = AsyncMock(side_effect=FloodWait(value=5))

    with patch("bot.workers.uploaders.upload.get_video_metadata", new_callable=AsyncMock, return_value=(100, 1920, 1080)), \
         patch("bot.workers.uploaders.upload.prepare_thumbnail", new_callable=AsyncMock, return_value="thumb.jpg"), \
         patch("bot.workers.uploaders.upload.tele.action"), \
         patch("bot.workers.uploaders.upload.tg_gate.record_flood_wait", new_callable=AsyncMock) as mock_record_fw, \
         patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep, \
         patch("bot.workers.uploaders.upload.decode"):

        result = await uploader.upload_video(
            caption="test_caption",
            filepath="video.mp4",
            fm="Folder info",
            from_user_id=123,
            message=message,
            reply=reply,
            thum="thumb.jpg",
        )

    assert result is None
    assert "FloodWait exceeded max retries" in uploader.upload_error
    assert message.reply_video.call_count == 1
    mock_record_fw.assert_called_once_with(5, method="reply_video")
    # Must not have slept for retry since no retries remain
    mock_sleep.assert_not_called()


@pytest.mark.asyncio
async def test_tg_gate_execute_message_not_modified_safe():
    """Verify tg_gate.execute gracefully catches and swallows Pyrogram MessageNotModified."""
    from pyrogram.errors import MessageNotModified
    from bot.utils.tg_gate import tg_gate

    mock_edit = AsyncMock(side_effect=MessageNotModified())
    res = await tg_gate.execute(mock_edit, "same_text")
    assert res is None


@pytest.mark.asyncio
async def test_coordinator_empty_connection_reset_error_name():
    """Verify coordinator reports ConnectionResetError even if exc has empty str representation."""
    from bot.workers.uploaders.coordinator import _upload_telegram

    with patch("bot.workers.uploaders.coordinator.TelegramUploader") as mock_up_cls:
        mock_up = MagicMock()
        mock_up.start = AsyncMock(side_effect=ConnectionResetError())
        mock_up.is_cancelled = False
        mock_up_cls.return_value = mock_up

        res = await _upload_telegram("video.mp4", 123, MagicMock(), "thumb.jpg", "cap", MagicMock(), 123, "id1")
        assert res.success is False
        assert res.state == "FAILED"
        assert res.error == "ConnectionResetError"


# ============================================================================
# PLAN-03 / Uploader: No Recurring Chat Action Contexts During Media Uploads
# ============================================================================

@pytest.mark.asyncio
async def test_uploader_upload_video_no_recurring_chat_action():
    """Verify that upload_video() does NOT invoke tele.action() recurring chat action context."""
    uploader = Uploader(sender=123, _id="test_no_tele_action:video")
    message = MagicMock()
    reply = MagicMock()
    reply.edit = AsyncMock()
    sent_video = MagicMock()
    message.reply_video = AsyncMock(return_value=sent_video)

    with patch("bot.workers.uploaders.upload.get_video_metadata", new_callable=AsyncMock, return_value=(100, 1920, 1080)), \
         patch("bot.workers.uploaders.upload.prepare_thumbnail", new_callable=AsyncMock, return_value="thumb.jpg"), \
         patch("bot.workers.uploaders.upload.tele.action") as mock_tele_action, \
         patch("bot.workers.uploaders.upload.decode"):

        result = await uploader.upload_video(
            caption="test_caption",
            filepath="video.mp4",
            fm="Folder info",
            from_user_id=123,
            message=message,
            reply=reply,
            thum="thumb.jpg",
        )

    assert result is sent_video
    assert uploader.upload_error is None
    message.reply_video.assert_called_once()
    mock_tele_action.assert_not_called()


@pytest.mark.asyncio
async def test_uploader_start_document_no_recurring_chat_action():
    """Verify that start() document upload does NOT invoke tele.action() recurring chat action context."""
    uploader = Uploader(sender=123, _id="test_no_tele_action:document")
    uploader.force_up_as_files = True
    message = MagicMock()
    reply = MagicMock()
    reply.edit = AsyncMock()
    sent_doc = MagicMock()
    message.reply_document = AsyncMock(return_value=sent_doc)

    with patch("bot.workers.uploaders.upload.prepare_thumbnail", new_callable=AsyncMock, return_value="thumb.jpg"), \
         patch("bot.workers.uploaders.upload.tele.action") as mock_tele_action, \
         patch("bot.workers.uploaders.upload.file_exists", return_value=True), \
         patch("bot.workers.uploaders.upload.decode"):

        result = await uploader.start(
            from_user_id=123,
            filepath="sample.txt",
            reply=reply,
            thum="thumb.jpg",
            caption="doc_caption",
            message=message,
        )

    assert result is sent_doc
    assert uploader.upload_error is None
    message.reply_document.assert_called_once()
    mock_tele_action.assert_not_called()



