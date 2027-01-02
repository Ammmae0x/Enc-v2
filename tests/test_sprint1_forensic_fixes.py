"""Regression tests for safe queue recovery and Stage 3 retirement."""

import asyncio
import errno
import os
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import pytest

from bot.config import _bot, conf
from bot.utils import ani_utils, db_utils, journal_utils, local_db_utils
from bot.utils.caption_template import clean_filename
from bot.workers.auto import pipeline, transcode
from bot.workers.handlers import e_callbacks
from bot.workers.uploaders.coordinator import UploadResult, UploadStageResult

QID = (-1001, 77)
OWNER = int(conf.OWNER.split()[0])
SUBMITTER = OWNER + 1
GIB = 1024**3


@pytest.fixture
def source_job(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    transcode.ejob.reset(force=True)
    transcode.einfo.reset()
    monkeypatch.setattr(conf, "LOG_CHANNEL", None)
    monkeypatch.setattr(conf, "DISK_MIN_FREE_GB", 0.0)
    monkeypatch.setattr(conf, "CACHE_DL", False)
    monkeypatch.setattr(conf, "PIPELINE_OVERLAP", False)
    monkeypatch.setattr(_bot, "quiet_mode", True)
    monkeypatch.setattr(transcode, "_update_quiet_dashboard", AsyncMock())
    monkeypatch.setattr(transcode, "_maybe_send_quiet_digest", AsyncMock())
    monkeypatch.setattr(transcode.tg_gate, "get_cached_user", AsyncMock(return_value=None))
    monkeypatch.setattr(transcode.asyncio, "sleep", AsyncMock())
    monkeypatch.setattr(transcode, "save2db", AsyncMock(return_value=True))
    monkeypatch.setattr(transcode, "save2db_queue_and_batches", AsyncMock(return_value=True))
    monkeypatch.setattr(transcode, "skip", Mock(wraps=transcode.skip))
    monkeypatch.setattr(transcode, "mark_file_as_done", Mock())
    monkeypatch.setattr(transcode, "downloader", Mock())

    lookup = AsyncMock()

    async def execute(func, *args, **_kwargs):
        if func is lookup:
            return await lookup(*args)
        return None

    monkeypatch.setattr(transcode.pyro, "get_messages", lookup)
    monkeypatch.setattr(transcode.tg_gate, "execute", execute)
    _bot.queue[QID] = ["src.mkv", (SUBMITTER, None), ("v1", "norm", ("tg", "None"), None, (False, None))]
    _bot.queue_meta[QID] = {"preset": "test"}
    return lookup


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [ConnectionError, TimeoutError, OSError, None])
async def test_transient_lookup_preserves_job_and_checkpoint(source_job, tmp_path, error):
    if error is not None:
        source_job.side_effect = error("temporary")
    else:
        source_job.return_value = None  # A cooldown suppressed by TelegramGate.
    source = tmp_path / "src.mkv"
    source.write_bytes(b"downloaded")
    journal_utils.record_checkpoint(QID, "DOWNLOADED", source_name="src.mkv", dl_path=str(source))

    await transcode.thing()

    source_job.assert_awaited_once_with(*QID)
    assert QID in _bot.queue
    assert _bot.queue_meta[QID]["preset"] == "test"
    assert _bot.queue_meta[QID]["retry"]["scope"] == "source_chat:-1001"
    assert journal_utils.load_valid_checkpoint(QID)["stage"] == "DOWNLOADED"
    assert not transcode.ejob.busy
    transcode.skip.assert_not_called()
    transcode.mark_file_as_done.assert_not_called()
    transcode.save2db.assert_awaited_once_with()
    transcode.downloader.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("empty", [True, False])
async def test_confirmed_missing_media_retires_job(source_job, empty):
    source_job.return_value = SimpleNamespace(id=QID[1], media=None, empty=empty)

    await transcode.thing()

    assert QID not in _bot.queue
    transcode.skip.assert_called_once_with(QID, force=True)
    assert transcode.save2db_queue_and_batches.await_args_list == [call()]


@pytest.mark.asyncio
async def test_deleted_message_resumes_encoded_checkpoint(source_job, monkeypatch, tmp_path):
    source_job.return_value = SimpleNamespace(id=QID[1], media=None, empty=True)
    output = tmp_path / "existing.mkv"
    output.write_bytes(b"encoded output")
    journal_utils.record_checkpoint(
        QID, "ENCODED", source_name="src.mkv", out_path=str(output), template_hash="previous-template"
    )
    monkeypatch.setattr(transcode, "parse", AsyncMock(return_value=("new.mkv", "Src")))
    monkeypatch.setattr(transcode, "dynamicthumb", AsyncMock(return_value=("Src", None, None, None)))
    monkeypatch.setattr(transcode, "custcap", AsyncMock(return_value="Src"))
    monkeypatch.setattr(transcode, "record_encode_history", AsyncMock())
    monkeypatch.setattr(transcode, "probe_media_details", AsyncMock(return_value={}))
    monkeypatch.setattr(transcode, "validate_input_file", AsyncMock())
    encode = AsyncMock()
    monkeypatch.setattr(transcode, "execute_encode_with_fallback", encode)
    upload = AsyncMock(return_value=UploadStageResult(telegram=UploadResult("telegram", True, "SUCCESS")))
    monkeypatch.setattr(transcode, "upload_to_all", upload)

    await transcode.thing()

    transcode.downloader.assert_not_called()
    encode.assert_not_awaited()
    upload.assert_awaited_once()
    assert upload.await_args.kwargs["filepath"] == str(output)
    assert upload.await_args.kwargs["message"] is None
    assert callable(upload.await_args.kwargs["dashboard_slot_sink"])


def test_local_pickle_failure_cleans_temp_and_propagates(monkeypatch, tmp_path, caplog):
    queue_file = tmp_path / "queue.pickle"
    meta_file = tmp_path / "meta.pickle"
    queue_file.write_bytes(b"previous snapshot")
    monkeypatch.setattr(local_db_utils, "local_qdb", str(queue_file))
    monkeypatch.setattr(local_db_utils, "local_qmdb", str(meta_file))
    replace = os.replace

    def fail_queue_replace(source, destination):
        if str(destination) == str(queue_file):
            raise OSError(errno.ENOSPC, "simulated full disk")
        replace(source, destination)

    monkeypatch.setattr(local_db_utils.os, "replace", fail_queue_replace)
    assert local_db_utils._atomic_pickle_dump({}, queue_file) is False
    assert local_db_utils.save2db_lcl("queue", {}, {QID: {"preset": "test"}}) is False
    assert queue_file.read_bytes() == b"previous snapshot"
    assert meta_file.is_file()
    assert not list(tmp_path.glob("*.tmp"))
    assert "[local_db] Persistence write incomplete" in caplog.text


def test_secondary_local_save_reports_incomplete_write(monkeypatch, caplog):
    monkeypatch.setattr(local_db_utils, "_atomic_pickle_dump", Mock(return_value=False))
    assert local_db_utils.save2db_lcl2("rss", {}) is False
    assert "Persistence write incomplete for rss" in caplog.text


@pytest.mark.asyncio
async def test_failed_save_does_not_advance_committed_sequence(monkeypatch):
    monkeypatch.setattr(db_utils, "database", None)
    monkeypatch.setattr(db_utils, "_db_write_seq", {})
    monkeypatch.setattr(db_utils, "_db_written_seq", {})
    writer = Mock(side_effect=[False, True])
    monkeypatch.setattr(db_utils, "save2db_lcl", writer)

    assert await db_utils.save2db() is False
    assert db_utils._db_written_seq == {}
    assert await db_utils.save2db() is True
    assert db_utils._db_written_seq == {"queue": 2}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "upload_state,failure",
    [
        ("SUCCESS", None),
        ("SUCCESS", "queue"),
        ("SUCCESS", "batches"),
        ("SUCCESS", "exception"),
        ("SUCCESS", "cancel"),
        ("CANCELLED", "queue"),
        ("FAILED", "batches"),
    ],
)
async def test_stage3_retirement_preserves_files_until_persisted(monkeypatch, tmp_path, upload_state, failure):
    from bot import batch_lock, queue_lock

    monkeypatch.chdir(tmp_path)
    cover = tmp_path / "temp" / "cover.jpg"
    cover.parent.mkdir()
    cover.write_bytes(b"cover")
    out = tmp_path / "encoded.mkv"
    src = tmp_path / "src.mkv"
    out.write_bytes(b"encoded")
    src.write_bytes(b"source")
    _bot.queue[QID] = ["src.mkv", (SUBMITTER, None), ("v1", "norm", ("tg", "None"), None, (False, None))]
    journal_utils.record_checkpoint(QID, "ENCODED", source_name="src.mkv", out_path=str(out), dl_path=str(src))
    ctx = pipeline.UploadJobContext(
        queue_id=QID, chat_id=QID[0], target_chat_id=QID[0], target_c_id=QID[0],
        enc_id=f"{QID[0]}:{QID[1]}", name="src.mkv", fname=out.name, out=str(out),
        video_cover_override=str(cover), dl_to_clean=str(src), quiet_mode=True, out_profile={"duration": 8.0},
    )
    saves = []

    async def save(db="queue"):
        assert queue_lock.owned_by_current_task() and batch_lock.owned_by_current_task()
        assert QID not in _bot.queue
        assert out.is_file()
        assert journal_utils.load_valid_checkpoint(QID)
        saves.append(db)
        if failure == "exception":
            raise OSError("persist failed")
        if failure == "cancel":
            raise asyncio.CancelledError
        return failure is None

    async def upload(**kwargs):
        result = UploadResult(
            "telegram", upload_state == "SUCCESS", upload_state,
            output_file_unique_id="stage3-output-uid",
        )
        if result.success:
            await kwargs["on_target_done"]("telegram", result)
        return UploadStageResult(telegram=result)

    monkeypatch.setattr(transcode, "upload_to_all", upload)
    monkeypatch.setattr(transcode, "save2db_queue_and_batches", save)
    monkeypatch.setattr(transcode, "record_encode_history", AsyncMock())
    monkeypatch.setattr(transcode, "_update_quiet_dashboard", AsyncMock())
    manager = pipeline.UploadPipelineManager()
    monkeypatch.setattr(manager, "_maybe_send_quiet_followups", AsyncMock())

    if failure == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await manager._process_job(ctx)
    else:
        await manager._process_job(ctx)

    if upload_state == "SUCCESS" and failure is None:
        transcode.record_encode_history.assert_awaited_once()
        assert transcode.record_encode_history.await_args.kwargs["output_file_unique_id"] == "stage3-output-uid"
    assert not cover.exists()
    assert (QID in _bot.queue) == bool(failure)
    assert saves == ["queue"]
    checkpoint = journal_utils.load_valid_checkpoint(QID)
    if failure:
        assert out.is_file() and src.is_file()
        assert checkpoint.get("uploaded_targets", []) == (["telegram"] if upload_state == "SUCCESS" else [])
    else:
        assert not out.exists() and not src.exists()
        assert checkpoint is None


@pytest.mark.asyncio
async def test_distinct_parts_survive_parsing_and_cleaning(monkeypatch):
    monkeypatch.setattr(_bot, "custom_rename", None)
    monkeypatch.setattr(ani_utils, "get_stream_info", AsyncMock(return_value=("eng", "")))
    monkeypatch.setattr(ani_utils, "get_codec", AsyncMock(return_value="HEVC"))
    monkeypatch.setattr(ani_utils, "get_file_tag", AsyncMock(return_value="ENG"))
    sources = [f"[Fan] Example - 01 [1080p].part{i:03}.mkv" for i in (1, 2, 3)]
    parsed = [(await ani_utils.parse(name, anilist=False))[0] for name in sources]
    assert parsed == sorted(set(parsed))
    for i, (source, name) in enumerate(zip(sources, parsed, strict=True), start=1):
        assert f"Part {i:03} [ENG]" in name
        assert ani_utils._extract_multipart_token(clean_filename(source)) == f"Part {i:03}"

    monkeypatch.setattr(_bot, "custom_rename", "{title}")
    cd_name = (await ani_utils.parse("Example CD1.mkv", anilist=False))[0]
    part_name = (await ani_utils.parse("Example Part 2.mkv", anilist=False))[0]
    assert ani_utils._extract_multipart_token(cd_name) == "CD 1"
    assert ani_utils._extract_multipart_token(part_name) == "Part 002"
    assert cd_name != part_name


@pytest.mark.parametrize("word", ["Apartment 001", "Partner 2", "CDROM1", "Discography 2"])
def test_multipart_detection_ignores_normal_words(word):
    assert ani_utils._extract_multipart_token(f"{word}.mkv") is None
    assert clean_filename(f"{word}.mkv") == f"{word}.mkv"


@pytest.mark.asyncio
@pytest.mark.parametrize("actor,allowed", [(OWNER, True), (SUBMITTER, True), (SUBMITTER + 1, False)])
async def test_watchdog_requires_owner_or_submitter(monkeypatch, actor, allowed):
    monkeypatch.setattr(_bot, "temp_users", [str(SUBMITTER + 1)])
    enc = SimpleNamespace(
        process=SimpleNamespace(returncode=None),
        user_id=SUBMITTER,
        is_stall_notice_active=Mock(return_value=True),
        claim_stall_notice=AsyncMock(return_value=True),
        handle_stall_action=AsyncMock(return_value="Skipped"),
    )
    edit = AsyncMock()
    answer = AsyncMock()
    monkeypatch.setattr(e_callbacks, "_resolve_encoder_job", Mock(return_value=("job", None, enc)))
    monkeypatch.setattr(e_callbacks, "edit_message", edit)
    monkeypatch.setattr(e_callbacks, "safe_callback_answer", answer)
    query = SimpleNamespace(
        from_user=SimpleNamespace(id=actor),
        message=SimpleNamespace(chat=SimpleNamespace(id=QID[0]), id=QID[1]),
        data="stl_s_job:attempt",
    )

    await e_callbacks.stall_watchdog_callback(transcode.pyro, query)

    if allowed:
        enc.handle_stall_action.assert_awaited_once_with("skip", canceller=actor)
    else:
        answer.assert_awaited_once_with(query, "Only the owner or job submitter can control this encode.", show_alert=True)
        enc.handle_stall_action.assert_not_awaited()
        edit.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("split_bytes", [0, 3 * GIB])
async def test_large_download_waits_for_staging_then_pauses(source_job, monkeypatch, split_bytes):
    source_job.return_value = SimpleNamespace(
        id=QID[1], empty=False, media=True, video=SimpleNamespace(file_size=4 * GIB)
    )
    monkeypatch.setattr(conf, "DISK_MIN_FREE_GB", 2.0)
    manager = pipeline.UploadPipelineManager()
    monkeypatch.setattr(pipeline, "upload_pipeline", manager)
    if split_bytes:
        manager._active_ctx = pipeline.UploadJobContext(
            queue_id=(QID[0], 78), chat_id=QID[0], target_chat_id=QID[0], target_c_id=QID[0],
            enc_id=f"{QID[0]}:78", name="active.mkv", fname="active.mkv", out="active.mkv",
            out_size=split_bytes, upload_targets=("telegram",),
        )
    wait_idle = AsyncMock()
    monkeypatch.setattr(manager, "wait_until_idle", wait_idle)
    # With staging alone the free space covers the input estimate but not the split.
    free_gb = 8.0 if split_bytes else 6.0
    disk = Mock(side_effect=lambda *, min_free_gb: {"ok": free_gb >= min_free_gb, "free_gb": free_gb})
    monkeypatch.setattr(transcode, "get_disk_guard_status", disk)
    monkeypatch.setattr(transcode, "bc_msg", AsyncMock())
    pause = Mock()
    monkeypatch.setattr(transcode.entime, "pause_indefinitely", pause)

    await transcode.thing()

    assert disk.call_args.kwargs["min_free_gb"] == 7.0 + split_bytes / GIB
    assert wait_idle.await_count == bool(split_bytes)
    pause.assert_called_once()
    transcode.downloader.assert_not_called()
    transcode.save2db.assert_not_awaited()
    assert QID in _bot.queue


@pytest.mark.parametrize("overrides", [None, ("7", "24")])
def test_wzgram_bot_upload_defaults_respect_overrides(overrides):
    keys = ("WZGRAM_UPLOAD_POOL_BOT", "WZGRAM_UPLOAD_RATE_BOT")
    child_env = os.environ.copy()
    for key in keys:
        child_env.pop(key, None)
    if overrides is not None:
        child_env.update(zip(keys, overrides, strict=True))
    output = subprocess.run(
        [sys.executable, "-c", f"import os, bot; print(*(os.environ[k] for k in {keys!r}))"],
        env=child_env,
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert tuple(output.stdout.strip().splitlines()[-1].split()) == (overrides or ("2", "16"))


@pytest.mark.asyncio
@pytest.mark.parametrize(("low_path", "free_gb", "required"), [
    ("downloads", 5.0, 6.0),
    ("encode", 2.5, 3.0),
    ("temp", 4.0, 5.0),
    (".", 1.5, 2.0),
    (None, 2.5, None),
])
async def test_foreground_guard_checks_separate_media_volumes(
    source_job, monkeypatch, tmp_path, low_path, free_gb, required
):
    for path in ("downloads", "encode", "temp"):
        (tmp_path / path).mkdir()
    source_job.return_value = SimpleNamespace(
        id=QID[1], empty=False, media=True, video=SimpleNamespace(file_size=4 * GIB)
    )
    monkeypatch.setattr(conf, "DISK_MIN_FREE_GB", 2.0)
    # Simulate distinct mounted filesystems, while retaining real stat fields
    # for unrelated filesystem and journal/persistence operations.
    real_stat = os.stat
    devices = {".": 101, "downloads": 102, "encode": 103, "temp": 104}

    def mounted_stat(path, *args, **kwargs):
        result = real_stat(path, *args, **kwargs)
        if isinstance(path, (str, os.PathLike)) and os.fspath(path) in devices:
            fields = list(result)
            fields[2] = devices[os.fspath(path)]
            return os.stat_result(fields)
        return result

    monkeypatch.setattr(os, "stat", mounted_stat)
    observed = []
    manager = pipeline.UploadPipelineManager()
    monkeypatch.setattr(pipeline, "upload_pipeline", manager)
    wait_idle = AsyncMock()
    monkeypatch.setattr(manager, "wait_until_idle", wait_idle)
    if low_path == "temp":
        manager._active_ctx = pipeline.UploadJobContext(
            queue_id=(QID[0], 78), chat_id=QID[0], target_chat_id=QID[0],
            target_c_id=QID[0], enc_id=f"{QID[0]}:78", name="active.mkv",
            fname="active.mkv", out="active.mkv", out_size=3 * GIB,
            upload_targets=("telegram",),
        )

    def disk_status(path=".", *, min_free_gb):
        observed.append((path, min_free_gb))
        free = free_gb if path == (low_path or ".") else 30.0
        return {"ok": free >= min_free_gb, "free_gb": free}

    monkeypatch.setattr(transcode, "get_disk_guard_status", disk_status)
    alert = AsyncMock()
    monkeypatch.setattr(transcode, "bc_msg", alert)
    pause = Mock()
    monkeypatch.setattr(transcode.entime, "pause_indefinitely", pause)

    if low_path is None:
        # Stop at the first downloader call. The separate app volume has
        # enough for its own floor, not the old combined 7 GiB estimate.
        transcode.downloader.side_effect = asyncio.CancelledError
        with pytest.raises(asyncio.CancelledError):
            await transcode.thing()
        pause.assert_not_called()
        transcode.downloader.assert_called_once()
        assert observed == [(".", 2.0), ("downloads", 6.0), ("encode", 3.0)]
    else:
        await transcode.thing()
        assert (low_path, required) in observed
        pause.assert_called_once()
        transcode.downloader.assert_not_called()
        assert low_path in alert.await_args.args[0]
    assert QID in _bot.queue
    assert wait_idle.await_count == (1 if low_path == "temp" else 0)


@pytest.mark.asyncio
async def test_previous_pass_cache_uses_owned_input_without_new_prefetch_id(source_job, tmp_path, monkeypatch):
    source = tmp_path / "downloads" / "src.mkv"
    source.parent.mkdir()
    source.write_bytes(b"previous pass input")
    source_job.return_value = SimpleNamespace(
        id=QID[1], empty=False, media=True, video=SimpleNamespace(file_size=source.stat().st_size)
    )
    monkeypatch.setitem(transcode._prev_pass_dl_paths, QID, str(source))
    monkeypatch.setattr(transcode, "cache_dl", AsyncMock(return_value=True))
    monkeypatch.setattr(transcode.ejob, "prev_dl_client", None)
    cache = AsyncMock(side_effect=asyncio.CancelledError)
    monkeypatch.setattr(transcode, "get_cached", cache)

    # Stop after reaching the verified previous-pass cache branch.
    with pytest.raises(asyncio.CancelledError):
        await transcode.thing()
    cache.assert_awaited_once()
    assert cache.await_args.args[0] == str(source)
    assert cache.await_args.kwargs["queue_id"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("evict_after_admission", [False, True])
async def test_ready_cache_is_not_reserved_twice_but_missing_cache_rechecks_full_input(
    source_job, monkeypatch, tmp_path, evict_after_admission
):
    from bot.workers.downloaders import dl_helpers

    target = tmp_path / "downloads" / "src.mkv"
    ready = target.parent / ".prefetch" / "owned.ready"
    ready.parent.mkdir(parents=True)
    with ready.open("wb") as stream:
        stream.truncate(4 * GIB)
    (tmp_path / "encode").mkdir()
    manager = dl_helpers.PrefetchManager()
    monkeypatch.setattr(dl_helpers, "prefetch_manager", manager)
    manager.register_ready(QID, str(ready), str(target), 4 * GIB)
    source_job.return_value = SimpleNamespace(
        id=QID[1], empty=False, media=True, video=SimpleNamespace(file_size=4 * GIB)
    )
    monkeypatch.setattr(conf, "DISK_MIN_FREE_GB", 2.0)
    observed = []

    def disk_status(path=".", *, min_free_gb):
        observed.append((path, min_free_gb))
        # Enough for the already-downloaded source's output, not a second
        # physical 4 GiB input on the same filesystem.
        return {"ok": 3.5 >= min_free_gb, "free_gb": 3.5}

    monkeypatch.setattr(transcode, "get_disk_guard_status", disk_status)
    monkeypatch.setattr(transcode, "bc_msg", AsyncMock())
    pause = Mock()
    monkeypatch.setattr(transcode.entime, "pause_indefinitely", pause)
    cache = AsyncMock(side_effect=asyncio.CancelledError)
    monkeypatch.setattr(transcode, "get_cached", cache)
    if evict_after_admission:
        async def disappeared(**_kwargs):
            manager.ready.pop(QID, None)
            return False
        monkeypatch.setattr(transcode, "cache_dl", disappeared)
        await transcode.thing()
        assert observed == [(".", 3.0), (".", 7.0)]
        pause.assert_called_once()
        cache.assert_not_awaited()
        transcode.downloader.assert_not_called()
    else:
        with pytest.raises(asyncio.CancelledError):
            await transcode.thing()
        assert observed == [(".", 3.0)]
        pause.assert_not_called()
        cache.assert_awaited_once()
    assert QID in _bot.queue
