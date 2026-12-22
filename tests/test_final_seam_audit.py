"""Final full-codebase & cross-batch seam audit regression tests (FS-01 through FS-06)."""

from __future__ import annotations

import asyncio
import contextlib
import os
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from bot import (
    batch_lock,
    pyro_errors,
    qb_lock,
    queue_lock,
    rss_dict_lock,
)
from bot.config import _bot, conf
from bot.utils import bot_utils, journal_utils, msg_utils, queue_utils, sample_utils
from bot.utils.bot_utils import sync_to_async, u_cancelled
from bot.utils.ui_utils import ui_button
from bot.workers.auto import transcode
from bot.workers.handlers import rebut, settings
from bot.workers.uploaders import coordinator, dump
from bot.workers.uploaders.coordinator import UploadResult, UploadStageResult
from bot.workers.uploaders.upload import Uploader

# ---------------------------------------------------------------------------
# FS-01: `max_output_ratio` completeness in settings snapshot/mutator/store
# ---------------------------------------------------------------------------


def test_fs01_max_output_ratio_roundtrip_and_validation(tmp_path):
    orig_ratio_bot = getattr(_bot, "max_output_ratio", None)
    had_ratio_bot = hasattr(_bot, "max_output_ratio")
    orig_ratio_conf = conf.MAX_OUTPUT_RATIO
    try:
        assert settings.ALLOWLISTED_SETTING_KEYS == set(settings.snapshot_runtime_settings().keys())

        applied = settings.update_runtime_setting("max_output_ratio", 0.825, persist=False)
        assert applied == 0.825
        assert _bot.max_output_ratio == 0.825
        assert conf.MAX_OUTPUT_RATIO == 0.825
        assert settings.snapshot_runtime_settings()["max_output_ratio"] == 0.825

        assert settings.update_runtime_setting("max_output_ratio", 0.1, persist=False) == 0.5
        assert settings.update_runtime_setting("max_output_ratio", 9.0, persist=False) == 2.0

        for bad in (True, False, float("nan"), float("inf"), float("-inf"), "abc"):
            with pytest.raises(ValueError):
                settings.update_runtime_setting("max_output_ratio", bad, persist=False)

        settings_path = str(tmp_path / ".settings.json")
        assert settings.update_runtime_setting("max_output_ratio", 0.91, persist=True, settings_path=settings_path) == 0.91

        _bot.max_output_ratio = 1.5
        conf.MAX_OUTPUT_RATIO = 1.5
        restored = settings.init_settings_on_startup(path=settings_path)
        assert restored.get("max_output_ratio") == 0.91
        assert _bot.max_output_ratio == 0.91
        assert conf.MAX_OUTPUT_RATIO == 0.91
    finally:
        conf.MAX_OUTPUT_RATIO = orig_ratio_conf
        if had_ratio_bot:
            _bot.max_output_ratio = orig_ratio_bot
        elif hasattr(_bot, "max_output_ratio"):
            delattr(_bot, "max_output_ratio")


# ---------------------------------------------------------------------------
# FS-02: Terminal & phase-transition edits bypass 30s throttle and clean state
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_fs02_getminfo_terminal_edit_bypasses_30s_throttle_and_cleans_u_cancelled(tmp_path):
    media_file = tmp_path / "sample_video.mkv"
    media_file.write_bytes(b"\x1a\x45\xdf\xa3" + b"\x00" * 64)

    status_edits: list[tuple[str, object]] = []

    async def _fake_edit_text(text, **kwargs):
        status_edits.append((text, kwargs.get("reply_markup")))
        return status_msg

    status_msg = SimpleNamespace(
        chat=SimpleNamespace(id=-10042),
        chat_id=-10042,
        id=777,
        delete=AsyncMock(),
        edit_text=_fake_edit_text,
    )

    rep_msg = MagicMock()
    rep_msg.id = 700
    rep_msg.text = None
    rep_msg.caption = "cap"
    rep_msg.document = True
    rep_msg.video = None
    rep_msg.file = SimpleNamespace(name="sample_video.mkv")
    rep_msg.reply = AsyncMock(return_value=status_msg)

    event = MagicMock()
    event.sender_id = 123456789
    event.chat_id = -10042
    event.id = 701
    event.is_reply = True
    event.delete = AsyncMock()
    event.get_reply_message = AsyncMock(return_value=rep_msg)

    client = MagicMock()
    client.get_messages = AsyncMock(return_value=rep_msg)

    dl_inst = MagicMock()
    dl_inst.is_cancelled = False
    dl_inst.download_error = None
    dl_inst.file_name = "sample_video.mkv"
    dl_inst.path = str(media_file)

    async def _fake_dl_start(*args, **kwargs):
        # Record a real throttled progress edit inside the 30s window right before finishing.
        await msg_utils.edit_message(
            status_msg,
            "Downloading 50%",
            buttons=[[ui_button("Cancel", data="cancel_dl")]],
            min_interval=30.0,
        )
        u_cancelled().append("-10042:777")
        return str(media_file)

    dl_inst.start = _fake_dl_start
    dl_inst.clean_download = AsyncMock()

    with (
        patch.object(rebut, "user_is_allowed", return_value=True),
        patch.object(rebut, "try_delete", AsyncMock()),
        patch.object(rebut, "downloader", return_value=dl_inst),
        patch.object(rebut, "info", AsyncMock(return_value="https://telegra.ph/test-minfo-01")),
        patch.object(rebut, "get_filename", return_value="sample_video.mkv"),
    ):
        await rebut.getminfo(event, "", client)

    # Progress edit + transition ("Generating media info") + terminal Telegraph link must all succeed.
    assert len(status_edits) == 3
    assert "Generating media info" in status_edits[1][0]
    assert "https://telegra.ph/test-minfo-01" in status_edits[2][0]
    assert status_edits[1][1] is None
    assert status_edits[2][1] is None
    assert "-10042:777" not in u_cancelled()


@pytest.mark.asyncio
async def test_fs02_en_download_terminal_edit_bypasses_throttle_and_cleans_u_cancelled(tmp_path):
    status_edits: list[str] = []

    async def _fake_edit_text(text, **kwargs):
        status_edits.append(text)
        return status_msg

    status_msg = SimpleNamespace(
        chat=SimpleNamespace(id=-10055),
        chat_id=-10055,
        id=888,
        edit_text=_fake_edit_text,
    )

    rep_msg = MagicMock()
    rep_msg.id = 800
    rep_msg.text = None
    rep_msg.caption = "cap"
    rep_msg.file = SimpleNamespace(name="ep01.mkv")
    rep_msg.reply = AsyncMock(return_value=status_msg)

    event = MagicMock()
    event.sender_id = 123456789
    event.chat_id = -10055
    event.id = 801
    event.is_reply = True
    event.delete = AsyncMock()
    event.get_reply_message = AsyncMock(return_value=rep_msg)

    client = MagicMock()
    client.get_messages = AsyncMock(return_value=rep_msg)

    dl_inst = MagicMock()
    dl_inst.is_cancelled = False
    dl_inst.download_error = None
    dl_inst.file_name = "ep01.mkv"

    async def _fake_dl_start(*args, **kwargs):
        await msg_utils.edit_message(
            status_msg,
            "Downloading 99%",
            buttons=[[ui_button("Cancel", data="cancel_dl")]],
            min_interval=30.0,
        )
        u_cancelled().append("-10055:888")
        return str(tmp_path / "ep01.mkv")

    dl_inst.start = _fake_dl_start

    rel_dir = f"downloads/fs02_{int(time.time() * 1000)}/"
    with (
        patch.object(rebut, "user_is_allowed", return_value=True),
        patch.object(rebut, "try_delete", AsyncMock()),
        patch.object(rebut, "downloader", return_value=dl_inst),
    ):
        await rebut.en_download(event, rel_dir, client)

    assert any("Saved to" in msg and "successfully" in msg for msg in status_edits)
    assert "-10055:888" not in u_cancelled()


# ---------------------------------------------------------------------------
# FS-03: `dumpdl` shutdown/cancellation stall & sticker/cancel-token cleanup
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_fs03_dumpdl_cancelled_skips_5s_sleep_and_sticker(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    src = tmp_path / "src_dump.mkv"
    src.write_bytes(b"0" * 128)

    header_msg = MagicMock()
    header_msg.chat = SimpleNamespace(id=-100777)
    header_msg.id = 10
    reply_msg = MagicMock()
    reply_msg.chat = SimpleNamespace(id=-100777)
    reply_msg.id = 11
    header_msg.reply = AsyncMock(return_value=reply_msg)

    upload_started = asyncio.Event()
    never_done = asyncio.Event()
    phase = ["before_upload"]
    sleeps_after_upload: list[float] = []
    orig_sleep = asyncio.sleep

    async def _tracked_sleep(sec):
        if phase[0] != "before_upload":
            sleeps_after_upload.append(sec)
        await orig_sleep(0)

    up_inst = MagicMock()
    up_inst.is_cancelled = False
    up_inst.upload_error = None

    async def _slow_upload(*args, **kwargs):
        phase[0] = "in_upload"
        u_cancelled().append("-100777:11")
        upload_started.set()
        await never_done.wait()

    up_inst.start = _slow_upload
    sticker_spy = AsyncMock()

    with (
        patch.object(conf, "DUMP_CHANNEL", -100777),
        patch.object(conf, "LOG_CHANNEL", 0),
        patch.object(dump, "parse_dl", AsyncMock(return_value="src_dump.mkv")),
        patch.object(dump, "uploader", return_value=up_inst),
        patch.object(dump, "pyro_unquoted_send", sticker_spy),
        patch("bot.workers.uploaders.dump.asyncio.sleep", side_effect=_tracked_sleep),
        patch.object(dump.tg_gate, "execute", AsyncMock(side_effect=[header_msg, reply_msg])),
    ):
        task = asyncio.create_task(dump.dumpdl(str(src), "src_dump.mkv", None, 123, MagicMock()))
        await upload_started.wait()
        t0 = time.monotonic()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        elapsed = time.monotonic() - t0

    assert elapsed < 1.0
    sticker_spy.assert_not_awaited()
    assert 5 not in sleeps_after_upload
    assert "-100777:11" not in u_cancelled()
    assert not (tmp_path / "dump" / "src_dump.mkv").exists()


@pytest.mark.asyncio
async def test_fs03_dumpdl_failed_upload_skips_sticker_and_forces_terminal_edit(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    src = tmp_path / "fail_dump.mkv"
    src.write_bytes(b"1" * 128)

    header_msg = MagicMock()
    header_msg.chat = SimpleNamespace(id=-100778)
    header_msg.id = 20
    reply_msg = MagicMock()
    reply_msg.chat = SimpleNamespace(id=-100778)
    reply_msg.id = 21
    header_msg.reply = AsyncMock(return_value=reply_msg)

    phase = ["before_upload"]
    sleeps_after_upload: list[float] = []
    orig_sleep = asyncio.sleep

    async def _tracked_sleep(sec):
        if phase[0] != "before_upload":
            sleeps_after_upload.append(sec)
        await orig_sleep(0)

    up_inst = MagicMock()
    up_inst.is_cancelled = False
    up_inst.upload_error = "BadRequest: MEDIA_INVALID"

    async def _fail_upload(*args, **kwargs):
        phase[0] = "after_upload"

    up_inst.start = _fail_upload

    edit_spy = AsyncMock(return_value=reply_msg)
    sticker_spy = AsyncMock()

    with (
        patch.object(conf, "DUMP_CHANNEL", -100778),
        patch.object(conf, "LOG_CHANNEL", 0),
        patch.object(dump, "parse_dl", AsyncMock(return_value="fail_dump.mkv")),
        patch.object(dump, "uploader", return_value=up_inst),
        patch.object(dump, "edit_message", edit_spy),
        patch.object(dump, "pyro_unquoted_send", sticker_spy),
        patch("bot.workers.uploaders.dump.asyncio.sleep", side_effect=_tracked_sleep),
        patch.object(dump.tg_gate, "execute", AsyncMock(side_effect=[header_msg, reply_msg])),
    ):
        await dump.dumpdl(str(src), "fail_dump.mkv", None, 123, MagicMock())

    edit_spy.assert_awaited_once()
    assert edit_spy.await_args.kwargs.get("force") is True
    assert edit_spy.await_args.kwargs.get("min_interval") == 0.0
    assert edit_spy.await_args.kwargs.get("buttons") == []
    assert "dump failed" in edit_spy.await_args.args[1]
    sticker_spy.assert_not_awaited()
    assert 5 not in sleeps_after_upload


# ---------------------------------------------------------------------------
# FS-04: `G2` (`upload_original`) post-encode resume protects source `dl`
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_fs04_resumed_upload_original_checkpoint_preserves_dl_and_syncs_filename(tmp_path, healthy_pipeline_disk):
    dl_dir = tmp_path / "downloads"
    dl_dir.mkdir(parents=True)
    dl_path = dl_dir / "Source.Anime.01.mkv"
    dl_path.write_bytes(b"original-video-bytes" * 16)

    q_key = (-1001, 61)
    src_msg = MagicMock(empty=False, media="video")
    orig_bloat = _bot.bloat_guard
    _bot.queue.clear()
    _bot.queue[q_key] = [
        "Source.Anime.01.mkv",
        (123456789, src_msg),
        ("v1", "None", ("tg", "None"), None, (False, "")),
    ]
    _bot.bloat_guard = True
    _bot.larger_output_policy = "warn"
    conf.PIPELINE_OVERLAP = False

    tmpl = "ffmpeg -i {} -c:v libx265 {}"
    journal_utils.record_checkpoint(
        q_key,
        "ENCODED",
        pass_index=0,
        dl_path=str(dl_path),
        out_path=str(dl_path),
        template_hash=journal_utils.make_template_hash(tmpl),
        batch_select=None,
        source_name="Source.Anime.01.mkv",
    )

    captured_upload_kwargs: list[dict] = []
    captured_einfo_current: list[object] = []
    captured_cap_fnames: list[str] = []
    removed_paths: list[str] = []

    async def _fake_custcap(*args, **kwargs):
        # custcap(name, fname, ...) passes `fname` as positional arg 1
        if len(args) > 1:
            captured_cap_fnames.append(args[1])
        return "cap"

    async def _fake_upload_to_all(**kwargs):
        captured_upload_kwargs.append(kwargs)
        captured_einfo_current.append(transcode.einfo.current)
        return UploadStageResult(
            telegram=UploadResult(
                destination="telegram",
                success=True,
                message=MagicMock(chat=SimpleNamespace(id=-1001), id=99, copy=AsyncMock()),
                messages=[],
            ),
            turbo=None,
        )

    def _track_s_remove(*paths, **kwargs):
        for p in paths:
            if p:
                removed_paths.append(str(p))

    status_msg = MagicMock(chat=SimpleNamespace(id=-1001), id=62, delete=AsyncMock(), reply=AsyncMock())
    patches = [
        patch("bot.workers.auto.transcode.get_next_processable_job", return_value=(q_key, _bot.queue[q_key])),
        patch("bot.workers.auto.transcode.get_var", return_value=False),
        patch("bot.workers.auto.transcode.asyncio.sleep", AsyncMock()),
        patch("bot.workers.auto.transcode.tg_gate.send_status_message", AsyncMock(return_value=status_msg)),
        patch(
            "bot.workers.auto.transcode.tg_gate.get_cached_user",
            AsyncMock(return_value=SimpleNamespace(id=123456789, first_name="Owner", mention=lambda **k: "@o")),
        ),
        patch("bot.workers.auto.transcode.tg_gate.safe_edit_message", AsyncMock()),
        patch("bot.workers.auto.transcode.tg_gate.execute", AsyncMock(return_value=status_msg)),
        # Force parse() to propose an unrelated encode/ output path to verify resume overrides file_name & out.
        patch("bot.workers.auto.transcode.parse", AsyncMock(return_value=("Encode_Name.mkv", "Encode_Meta"))),
        patch("bot.workers.auto.transcode.dynamicthumb", AsyncMock(return_value=("Show", "1", None, "GRP"))),
        patch("bot.workers.auto.transcode.validate_input_file", AsyncMock(return_value=(True, None))),
        patch("bot.workers.auto.transcode.get_file_duration", AsyncMock(return_value=24.0)),
        patch("bot.workers.auto.transcode.custcap", side_effect=_fake_custcap),
        patch("bot.workers.auto.transcode.encoder", side_effect=AssertionError("Should not re-encode on ENCODED resume")),
        patch("bot.workers.auto.transcode.evaluate_larger_output_policy", side_effect=AssertionError("Should not re-evaluate size guard on resumed original")),
        patch.object(_bot, "auto_sample", False),
        patch.object(_bot, "auto_sheet", False),
        patch("bot.workers.auto.transcode.info", AsyncMock(return_value="https://telegra.ph/test-src")),
        patch("bot.utils.screenshot_utils.generate_screenshots", AsyncMock(return_value=[])),
        patch("bot.workers.auto.transcode.upload_to_all", side_effect=_fake_upload_to_all),
        # Multi-pass still pending -> pass 1 remains so dl must NOT be deleted when out == dl!
        patch("bot.workers.auto.transcode.ejob.pending", return_value="ffmpeg2.txt"),
        patch("bot.workers.auto.transcode.ejob.get_template", return_value=tmpl),
        patch("bot.workers.auto.transcode.ejob.jobs", return_value=2),
        patch("bot.workers.auto.transcode.cache_dl", AsyncMock()),
        patch("bot.workers.auto.transcode.edit_message", AsyncMock()),
        patch("bot.workers.auto.transcode.reply_message", AsyncMock()),
        patch("bot.workers.auto.transcode.save2db", AsyncMock()),
        patch("bot.workers.auto.transcode.s_remove", side_effect=_track_s_remove),
    ]
    try:
        with contextlib.ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            await transcode.thing()

        assert len(captured_upload_kwargs) == 1
        assert os.path.abspath(captured_upload_kwargs[0]["filepath"]) == os.path.abspath(str(dl_path))
        assert captured_einfo_current == ["Source.Anime.01.mkv"]
        assert captured_cap_fnames == ["Source.Anime.01.mkv"]
        assert os.path.abspath(str(dl_path)) not in {os.path.abspath(p) for p in removed_paths}
        assert dl_path.exists()
    finally:
        _bot.bloat_guard = orig_bloat
        _bot.queue.clear()


# ---------------------------------------------------------------------------
# FS-05: Permanent Telegram 400 BadRequest sets `retryable=False`
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_fs05_permanent_bad_request_marked_non_retryable(tmp_path):
    sample_file = tmp_path / "video.mkv"
    sample_file.write_bytes(b"payload" * 32)

    reply_msg = MagicMock()
    reply_msg.chat = SimpleNamespace(id=-10099)
    reply_msg.id = 55
    source_msg = MagicMock()
    source_msg.reply_document = AsyncMock(side_effect=pyro_errors.BadRequest("CHAT_WRITE_FORBIDDEN"))
    source_msg.reply_video = AsyncMock(side_effect=pyro_errors.BadRequest("CHAT_WRITE_FORBIDDEN"))

    with (
        patch("bot.workers.uploaders.upload.prepare_thumbnail", AsyncMock(return_value=None)),
        patch("bot.workers.uploaders.upload.get_video_metadata", AsyncMock(return_value=(10, 1280, 720))),
        patch("bot.workers.uploaders.upload.edit_message", AsyncMock()),
        patch("bot.workers.uploaders.upload.s_remove"),
        patch.object(conf, "UAV", False),
        patch.object(_bot, "spoiler_mode", False),
        patch.object(_bot, "auto_split_2gb", False),
        patch.object(conf, "AUTO_SPLIT_2GB", False),
    ):
        res = await coordinator._upload_telegram(
            chat_id=-10099,
            filepath=str(sample_file),
            reply_msg=reply_msg,
            thumb=None,
            caption="cap",
            message=source_msg,
            sender_id=123456789,
            _id="-10099:55",
        )

    assert res.success is False
    assert res.state == "FAILED"
    assert res.retryable is False
    assert "BadRequest" in (res.error or "")

    # Transient FloodWait > 60s on video upload should remain retryable=True
    source_msg.reply_video = AsyncMock(side_effect=pyro_errors.FloodWait(120))
    up = Uploader(sender=123456789, _id="-10099:56")
    with (
        patch("bot.workers.uploaders.upload.prepare_thumbnail", AsyncMock(return_value=None)),
        patch("bot.workers.uploaders.upload.get_video_metadata", AsyncMock(return_value=(10, 1280, 720))),
        patch("bot.workers.uploaders.upload.edit_message", AsyncMock()),
        patch("bot.workers.uploaders.upload.tg_gate.record_flood_wait", AsyncMock()),
        patch("bot.workers.uploaders.upload.s_remove"),
    ):
        res_fw = await up.start(-10099, str(sample_file), reply_msg, None, "cap", source_msg, force_video=True)
    assert res_fw is None
    assert up.upload_retryable is True


# ---------------------------------------------------------------------------
# FS-06: Global locks/semaphores & sync_to_async across distinct event loops
# ---------------------------------------------------------------------------


def test_fs06_locks_and_media_tool_semaphore_work_across_distinct_event_loops():
    async def _exercise_loop() -> tuple[int, bool]:
        sem = sample_utils.get_media_tool_semaphore()
        active_sem_users = 0
        max_concurrent = 0
        lock_overlap = False

        async def _worker(lock_obj):
            nonlocal active_sem_users, max_concurrent, lock_overlap
            async with lock_obj:
                if lock_obj is queue_lock and not lock_obj.locked():
                    lock_overlap = True
                await asyncio.sleep(0)
            async with sem:
                active_sem_users += 1
                max_concurrent = max(max_concurrent, active_sem_users)
                await asyncio.sleep(0)
                active_sem_users -= 1

        for lock_obj in (queue_lock, batch_lock, qb_lock, rss_dict_lock, queue_utils._queue_status_lock):
            await asyncio.gather(_worker(lock_obj), _worker(lock_obj))

        res = await sync_to_async(lambda a, b: a + b, 20, 22)
        return res, (max_concurrent == 1 and not lock_overlap)

    for _ in range(2):
        loop = asyncio.new_event_loop()
        try:
            total, ok = loop.run_until_complete(_exercise_loop())
            assert total == 42
            assert ok is True
        finally:
            loop.close()

    assert bot_utils.THREADPOOL is not None
