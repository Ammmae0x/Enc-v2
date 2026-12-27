import asyncio
import gc
from unittest.mock import AsyncMock, MagicMock, mock_open, patch

import pytest

from bot.config import _bot
from bot.workers.auto.transcode import thing
from bot.workers.uploaders.coordinator import UploadResult, UploadStageResult


@pytest.mark.asyncio
@pytest.mark.parametrize("gallery_gate_state", ["ready", "recover", "tight", "cancelled"])
@pytest.mark.parametrize("known_short_sample", [False, True])
@pytest.mark.parametrize("original_present,screenshot_source,contact_sheet_source", [
    (True, "original", "encoded"),
    (True, "encoded", "original"),
    (False, "original", "original"),
])
async def test_thing_post_upload_screenshot_pipeline_success(
    tmp_path, monkeypatch, original_present, screenshot_source, contact_sheet_source, healthy_pipeline_disk,
    gallery_gate_state, recwarn, known_short_sample,
):
    """
    Regression & Integration Test for the production failure:
    Verifies that when video upload succeeds, the post-upload screenshot pipeline:
    - Does NOT crash with NameError: name 'os' is not defined
    - Uses the independently selected screenshot and contact sheet sources
    - Invokes upload_screenshot_gallery with the generated screenshots
    - Completes the job cleanly and removes it from the queue without re-processing
    """
    from bot.utils import telemetry

    async def gate(label, **kwargs):
        if label == "gallery":
            if gallery_gate_state == "cancelled":
                raise asyncio.CancelledError
            return gallery_gate_state == "ready"
        if label == "gallery_retry":
            return gallery_gate_state != "tight"
        return True

    gate_mock = AsyncMock(side_effect=gate)
    monkeypatch.setattr(telemetry, "wait_for_stage3_ram_gate", gate_mock)
    monkeypatch.setattr(telemetry, "should_serialize_stage3", lambda: True)
    raw_path = tmp_path / "raw_downloaded_video.mkv"
    if original_present:
        raw_path.touch()
    monkeypatch.setattr(_bot, "screenshot_source", screenshot_source)
    monkeypatch.setattr(_bot, "contact_sheet_source", contact_sheet_source)
    monkeypatch.setattr(_bot, "auto_sheet", original_present)
    if known_short_sample:
        monkeypatch.setattr(_bot, "auto_sample", True)
        monkeypatch.setattr(_bot, "auto_sample_min_duration", 90)
        monkeypatch.setattr("bot.utils.media_profile.probe_media_profile", AsyncMock(return_value={"duration": 30.0}))

    mock_sheet = AsyncMock(return_value=(str(tmp_path / "sheet.jpg"), {}))
    q_key = (12345, 101)
    mock_msg = MagicMock()
    mock_msg.chat.id = 12345
    mock_msg.id = 101
    mock_msg.empty = False
    mock_msg.media = "video"
    mock_msg.reply = AsyncMock()

    _bot.queue.clear()
    _bot.queue[q_key] = [
        "test_video.mkv",
        (12345, mock_msg),
        (None, None, ("tg", "None"), None, (False, None)),
    ]
    _bot.paused.clear()

    mock_up_message = MagicMock()
    mock_up_message.id = 9999
    mock_up_message.reply = AsyncMock()
    mock_up_message.copy = AsyncMock()

    mock_upload_stage = UploadStageResult(
        telegram=UploadResult(destination="telegram", success=True, message=mock_up_message),
        turbo=None,
    )

    mock_gen_screenshots = AsyncMock(return_value=[
        (10.0, "ss_01.jpg"),
        (20.0, "ss_02.jpg"),
    ])
    mock_upload_gallery = AsyncMock(return_value=[MagicMock(), MagicMock()])

    mock_encoder = MagicMock()
    mock_encoder.process.returncode = 0
    mock_encoder.start = AsyncMock()
    mock_encoder.callback = AsyncMock()
    mock_encoder.await_completion = AsyncMock(return_value=(b"", b""))

    def fake_file_exists(p):
        # Prevent reading non-existent mux.txt
        if "mux" in str(p):
            return False
        return True

    async def run_thing():
        if gallery_gate_state == "cancelled":
            with pytest.raises(asyncio.CancelledError):
                await thing()
        else:
            await thing()

    with patch("bot.workers.auto.transcode.get_var", return_value=False),          patch("bot.workers.auto.transcode.asyncio.sleep", new_callable=AsyncMock),          patch("bot.workers.auto.transcode.pyro.get_messages", new_callable=AsyncMock, return_value=mock_msg),          patch("bot.workers.auto.transcode.downloader") as mock_dl_cls,          patch("bot.workers.auto.transcode.encoder", return_value=mock_encoder),          patch("bot.workers.auto.transcode.validate_input_file", new_callable=AsyncMock, return_value=(True, None)),          patch("bot.workers.auto.transcode.validate_output_file", new_callable=AsyncMock, return_value=(True, None)),          patch("bot.workers.auto.transcode.upload_to_all", new_callable=AsyncMock, return_value=mock_upload_stage) as mock_upload,          patch("bot.workers.auto.transcode.save2db", new_callable=AsyncMock),          patch("bot.workers.auto.transcode.s_remove"),          patch("bot.workers.auto.transcode.info", new_callable=AsyncMock, return_value="http://mediainfo"),          patch("bot.workers.auto.transcode.forward_", new_callable=AsyncMock),          patch("bot.workers.auto.transcode.size_of", return_value=1000000),          patch("bot.workers.auto.transcode.file_exists", side_effect=fake_file_exists),          patch("bot.workers.auto.transcode.ejob.pending", side_effect=["dummy_param.txt", None, None, None]),          patch("builtins.open", mock_open(read_data="ffmpeg -i {} -c copy {}")),          patch("bot.utils.screenshot_utils.generate_screenshots", mock_gen_screenshots),          patch("bot.workers.uploaders.gallery.upload_screenshot_gallery", mock_upload_gallery), patch("bot.utils.sheet_utils.generate_contact_sheet", mock_sheet), patch("bot.utils.sheet_utils.upload_contact_sheet", AsyncMock()):

        mock_dl_inst = MagicMock()
        mock_dl_inst.is_cancelled = False
        mock_dl_inst.download_error = None
        mock_dl_inst.path = str(raw_path)
        mock_dl_inst.clean_download = AsyncMock()
        mock_dl_inst.start = AsyncMock(return_value=str(raw_path))
        mock_dl_cls.return_value = mock_dl_inst

        # Execute thing()
        await run_thing()

    if gallery_gate_state == "cancelled":
        mock_upload.assert_called_once()
        assert gate_mock.await_args_list[-1].args == ("gallery",)
        gc.collect()
        assert not [w for w in recwarn if "was never awaited" in str(w.message)]
        mock_sheet.assert_not_awaited()
        mock_upload_gallery.assert_not_awaited()
        return

    # 1. Verify video upload was called once
    mock_upload.assert_called_once()

    # 2. Verify screenshot generation was called
    output_path = mock_upload.await_args.kwargs["filepath"]
    if gallery_gate_state == "tight":
        mock_gen_screenshots.assert_not_awaited()
    else:
        mock_gen_screenshots.assert_called_once()
        passed_video_path = mock_gen_screenshots.call_args[1]["video_path"]
        expected_screens = str(raw_path) if original_present and screenshot_source == "original" else output_path
        assert passed_video_path == expected_screens
    if original_present:
        expected_sheet = str(raw_path) if contact_sheet_source == "original" else output_path
        assert mock_sheet.await_args.args[0] == expected_sheet
        assert mock_sheet.await_args.kwargs["prefetched_frames"] is None
    else:
        mock_sheet.assert_not_awaited()

    # 4. Verify gallery upload was invoked with the screenshots and replied to the video message
    if gallery_gate_state == "tight":
        mock_upload_gallery.assert_not_awaited()
    else:
        mock_upload_gallery.assert_called_once()
        gallery_kwargs = mock_upload_gallery.call_args[1]
        assert gallery_kwargs["reply_to_message_id"] == 9999
        assert len(gallery_kwargs["screenshot_items"]) == 2

    if known_short_sample:
        assert any(call.args[0] == "auto_sample" for call in gate_mock.await_args_list) == (gallery_gate_state != "ready" or original_present)

    # All positive waits (including gallery_retry) for this delivered job share one advisory state.
    states = [call.kwargs["cache_advice"] for call in gate_mock.await_args_list]
    assert states and all(state is states[0] for state in states)
    assert states[0].output_path

    # 5. Verify the job was popped from queue and completed
    assert q_key not in _bot.queue
    if gallery_gate_state != "ready":
        gate_mock.assert_any_await(
            "gallery_retry",
            max_wait_s=8.0,
            cache_advice=states[0],
            allow_degraded=True,
        )
    else:
        assert all(call.args[0] != "gallery_retry" for call in gate_mock.await_args_list)


@pytest.mark.asyncio
async def test_thing_post_upload_screenshot_failure_isolated(healthy_pipeline_disk):
    """
    Verifies that if screenshot gallery fails (e.g. exception during extraction/upload):
    - The failure is caught and logged
    - The successfully uploaded video is NOT failed or re-uploaded
    - The job still completes and is removed from the queue
    """
    q_key = (12345, 102)
    mock_msg = MagicMock()
    mock_msg.chat.id = 12345
    mock_msg.id = 102
    mock_msg.empty = False
    mock_msg.media = "video"
    mock_msg.reply = AsyncMock()

    _bot.queue.clear()
    _bot.queue[q_key] = [
        "test_video_2.mkv",
        (12345, mock_msg),
        (None, None, ("tg", "None"), None, (False, None)),
    ]
    _bot.paused.clear()

    mock_up_message = MagicMock()
    mock_up_message.id = 8888
    mock_up_message.reply = AsyncMock()
    mock_up_message.copy = AsyncMock()

    mock_upload_stage = UploadStageResult(
        telegram=UploadResult(destination="telegram", success=True, message=mock_up_message),
        turbo=None,
    )

    mock_encoder = MagicMock()
    mock_encoder.process.returncode = 0
    mock_encoder.start = AsyncMock()
    mock_encoder.callback = AsyncMock()
    mock_encoder.await_completion = AsyncMock(return_value=(b"", b""))

    # Simulate screenshot generation raising an unexpected error
    mock_failing_screenshots = AsyncMock(side_effect=RuntimeError("FFmpeg screenshot extraction failed"))

    def fake_file_exists(p):
        if "mux" in str(p):
            return False
        return True

    with patch("bot.workers.auto.transcode.get_var", return_value=False),          patch("bot.workers.auto.transcode.asyncio.sleep", new_callable=AsyncMock),          patch("bot.workers.auto.transcode.pyro.get_messages", new_callable=AsyncMock, return_value=mock_msg),          patch("bot.workers.auto.transcode.downloader") as mock_dl_cls,          patch("bot.workers.auto.transcode.encoder", return_value=mock_encoder),          patch("bot.workers.auto.transcode.validate_input_file", new_callable=AsyncMock, return_value=(True, None)),          patch("bot.workers.auto.transcode.validate_output_file", new_callable=AsyncMock, return_value=(True, None)),          patch("bot.workers.auto.transcode.upload_to_all", new_callable=AsyncMock, return_value=mock_upload_stage) as mock_upload,          patch("bot.workers.auto.transcode.save2db", new_callable=AsyncMock),          patch("bot.workers.auto.transcode.s_remove"),          patch("bot.workers.auto.transcode.info", new_callable=AsyncMock, return_value="http://mediainfo"),          patch("bot.workers.auto.transcode.forward_", new_callable=AsyncMock),          patch("bot.workers.auto.transcode.size_of", return_value=1000000),          patch("bot.workers.auto.transcode.file_exists", side_effect=fake_file_exists),          patch("bot.workers.auto.transcode.ejob.pending", side_effect=["dummy_param.txt", None, None, None]),          patch("builtins.open", mock_open(read_data="ffmpeg -i {} -c copy {}")),          patch("bot.utils.screenshot_utils.generate_screenshots", mock_failing_screenshots):

        mock_dl_inst = MagicMock()
        mock_dl_inst.is_cancelled = False
        mock_dl_inst.download_error = None
        mock_dl_inst.path = "raw_downloaded_video.mkv"
        mock_dl_inst.clean_download = AsyncMock()
        mock_dl_inst.start = AsyncMock(return_value="raw_downloaded_video.mkv")
        mock_dl_cls.return_value = mock_dl_inst

        # thing() should complete without raising
        await thing()

    # Video upload was called once and not retried
    mock_upload.assert_called_once()
    # Video job finished and removed from queue despite screenshot failure
    assert q_key not in _bot.queue


@pytest.mark.asyncio
async def test_thing_screenshot_pipeline_not_invoked_if_video_upload_fails():
    """
    Verifies that if video upload fails, screenshot generation is never called.
    """
    q_key = (12345, 103)
    mock_msg = MagicMock()
    mock_msg.chat.id = 12345
    mock_msg.id = 103
    mock_msg.empty = False
    mock_msg.media = "video"
    mock_msg.reply = AsyncMock()

    _bot.queue.clear()
    _bot.queue[q_key] = [
        "test_video_3.mkv",
        (12345, mock_msg),
        (None, None, ("tg", "None"), None, (False, None)),
    ]
    _bot.paused.clear()

    mock_upload_stage = UploadStageResult(
        telegram=UploadResult(destination="telegram", success=False, error="Upload failed"),
        turbo=None,
    )

    mock_encoder = MagicMock()
    mock_encoder.process.returncode = 0
    mock_encoder.start = AsyncMock()
    mock_encoder.callback = AsyncMock()
    mock_encoder.await_completion = AsyncMock(return_value=(b"", b""))

    mock_gen_screenshots = AsyncMock()

    def fake_file_exists(p):
        if "mux" in str(p):
            return False
        return True

    with patch("bot.workers.auto.transcode.get_var", return_value=False),          patch("bot.workers.auto.transcode.asyncio.sleep", new_callable=AsyncMock),          patch("bot.workers.auto.transcode.pyro.get_messages", new_callable=AsyncMock, return_value=mock_msg),          patch("bot.workers.auto.transcode.downloader") as mock_dl_cls,          patch("bot.workers.auto.transcode.encoder", return_value=mock_encoder),          patch("bot.workers.auto.transcode.validate_input_file", new_callable=AsyncMock, return_value=(True, None)),          patch("bot.workers.auto.transcode.validate_output_file", new_callable=AsyncMock, return_value=(True, None)),          patch("bot.workers.auto.transcode.upload_to_all", new_callable=AsyncMock, return_value=mock_upload_stage),          patch("bot.workers.auto.transcode.save2db", new_callable=AsyncMock),          patch("bot.workers.auto.transcode.s_remove"),          patch("bot.workers.auto.transcode.file_exists", side_effect=fake_file_exists),          patch("bot.workers.auto.transcode.ejob.pending", side_effect=["dummy_param.txt", None, None, None]),          patch("builtins.open", mock_open(read_data="ffmpeg -i {} -c copy {}")),          patch("bot.utils.screenshot_utils.generate_screenshots", mock_gen_screenshots):

        mock_dl_inst = MagicMock()
        mock_dl_inst.is_cancelled = False
        mock_dl_inst.download_error = None
        mock_dl_inst.path = "raw_downloaded_video.mkv"
        mock_dl_inst.clean_download = AsyncMock()
        mock_dl_inst.start = AsyncMock(return_value="raw_downloaded_video.mkv")
        mock_dl_cls.return_value = mock_dl_inst

        await thing()

    # Screenshot generation must NOT have been called
    mock_gen_screenshots.assert_not_called()
