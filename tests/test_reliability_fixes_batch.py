"""Regression tests for reliability fixes batch (ladder, atomic SQLite, shutdown flush, split retry, download cancel, lock reentrancy)."""

from __future__ import annotations

import asyncio
import os
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiohttp.test_utils import TestClient, TestServer

from bot import _LoopBoundLock, queue_lock
from bot.config import _bot, conf
from bot.startup import after as after_mod
from bot.utils import backup_utils, bot_utils, db_utils, local_db_utils, sample_utils
from bot.utils.bot_utils import Qbit_c
from bot.web import api as web_api
from bot.web.server import create_app
from bot.workers.auto import transcode as transcode_mod
from bot.workers.downloaders.download import Downloader
from bot.workers.uploaders import coordinator as coord_mod
from tests.dashboard_client import dashboard_post


@pytest.mark.asyncio
@pytest.mark.parametrize("softsub", [False, True])
async def test_ladder_multi_rung_uses_upload_stage_overall_success(tmp_path, monkeypatch, softsub):
    """P0: /ladder _lad_deliver reads UploadStageResult.overall_success (no AttributeError on missing any_success)."""
    dl_dir = tmp_path / "downloads"
    enc_dir = tmp_path / "encode"
    dl_dir.mkdir()
    enc_dir.mkdir()

    src_file = dl_dir / "ladder_src.mkv"
    src_file.write_bytes(b"S" * 1024)
    out_file = enc_dir / "ladder_out.mkv"

    qid = (-100900, 1)
    orig_q = dict(_bot.queue)
    orig_meta = dict(_bot.queue_meta)
    orig_batch = dict(_bot.batch_queue)
    orig_paused = list(_bot.paused)
    _bot.paused.clear()
    _bot.queue.clear()
    _bot.queue_meta.clear()
    _bot.batch_queue.clear()
    _bot.queue[qid] = [
        "ladder_src.mkv",
        (123456789, MagicMock(id=1, media=True, empty=False)),
        ("v1", "norm", ("tg", "None"), None, (False, None)),
    ]
    _bot.queue_meta[qid] = {"ladder": [720, 480]}
    if softsub:
        from bot.utils import web_subs

        monkeypatch.chdir(tmp_path)
        path = "temp/web_subs/" + "b" * 32 + ".srt"
        web_subs.store(path, b"1\n00:00:00,000 --> 00:00:00,900\nUploaded\n")
        _bot.queue_meta[qid].update(web_subtitle=path, subtitle_mode="softsub")
        monkeypatch.setattr(_bot, "audio_lang_filter", "jpn")
        monkeypatch.setattr(_bot, "subtitle_hygiene", True)
        monkeypatch.setattr(_bot, "subtitle_lang_filter", "eng")
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "color=s=320x240:d=1",
            "-f", "lavfi", "-i", "anullsrc=d=1", "-i", path,
            "-map", "0:v", "-map", "1:a", "-map", "1:a", "-map", "2:s",
            "-metadata:s:a:0", "language=eng", "-metadata:s:a:1", "language=jpn",
            "-metadata:s:s:0", "language=fra", "-c:s", "srt", str(src_file),
        )
        assert await proc.wait() == 0
    monkeypatch.setattr(conf, "PIPELINE_OVERLAP", False)
    # This regression exercises ladder delivery, not the idle/stability
    # intervals. Preserve the coroutine yield and verify both delays without
    # actually waiting three seconds per parametrized case.
    observed_delays = []
    real_sleep = asyncio.sleep

    async def fixture_sleep(delay, *args, **kwargs):
        observed_delays.append(delay)
        if delay in (1.0, 2.0):
            return await real_sleep(0, *args, **kwargs)
        return await real_sleep(delay, *args, **kwargs)

    monkeypatch.setattr(
        transcode_mod, "asyncio", SimpleNamespace(**{**vars(asyncio), "sleep": fixture_sleep})
    )

    dl_obj = MagicMock(
        path=str(src_file),
        is_cancelled=False,
        download_error=None,
        dl_info=False,
        start=AsyncMock(return_value=str(src_file)),
        un_register=MagicMock(),
        clean_download=AsyncMock(),
    )

    encoded_outputs: list[str] = []

    class _FakeLadderEncoder:
        def __init__(self, *_a, **_kw):
            self.process = SimpleNamespace(returncode=0)
            self.is_cancelled = False
            self._killed_by_watchdog = False
            self._stall_action = None
            self._progress_state = None
            self._oom_fallback_used = False

    async def _fake_exec_encode(*, rung_out=None, out=None, **_kw):
        target = rung_out or out
        encoded_outputs.append(os.path.basename(target))
        if softsub:
            import json

            process = await asyncio.create_subprocess_exec(*_kw["cmd"], stderr=asyncio.subprocess.DEVNULL)
            assert await process.wait() == 0
            probe = await asyncio.create_subprocess_exec(
                "ffprobe", "-v", "error", "-show_streams", "-of", "json", target,
                stdout=asyncio.subprocess.PIPE,
            )
            streams = json.loads((await probe.communicate())[0])["streams"]
            assert [st["codec_type"] for st in streams] == ["video", "audio", "subtitle"]
            assert streams[1]["tags"]["language"] == "jpn"
            return _FakeLadderEncoder(), 0, b"", b""
        with open(target, "wb") as fh:
            fh.write(b"R" * 512)
        return _FakeLadderEncoder(), 0, b"", b""

    upload_titles: list[str] = []

    async def _fake_upload_to_all(**kw):
        upload_titles.append(kw["title"])
        stage = coord_mod.UploadStageResult(
            telegram=coord_mod.UploadResult(
                destination="telegram",
                success=True,
                state="SUCCESS",
                message=SimpleNamespace(id=len(upload_titles) + 100),
            )
        )
        assert not hasattr(stage, "any_success")
        assert stage.overall_success is True
        return stage

    ff_tmpl = tmp_path / "ffmpeg_ladder.txt"
    ff_tmpl.write_text('ffmpeg -i "{}" -c:v libx265 "{}" -y\n', encoding="utf-8")

    try:
        with (
            patch("bot.utils.bot_utils.ffmpeg_file", str(ff_tmpl)),
            patch.object(transcode_mod, "ffmpeg_file", str(ff_tmpl)),
        ):
            transcode_mod.ejob.reset(force=True)
            with ExitStack() as stack:
                for p in (
                    patch.object(transcode_mod, "get_disk_guard_status", return_value={"ok": True, "free_gb": 50.0}),
                    patch.object(transcode_mod.tg_gate, "get_cached_user", AsyncMock(return_value=SimpleNamespace(first_name="Owner"))),
                    patch.object(transcode_mod.tg_gate, "send_status_message", AsyncMock(return_value=None)),
                    patch.object(transcode_mod.tg_gate, "safe_edit_message", AsyncMock()),
                    patch.object(transcode_mod.tg_gate, "execute", AsyncMock(return_value=None)),
                    patch.object(transcode_mod, "edit_message", AsyncMock()),
                    patch.object(transcode_mod, "reply_message", AsyncMock()),
                    patch.object(transcode_mod, "downloader", return_value=dl_obj),
                    patch.object(transcode_mod, "cache_dl", AsyncMock(return_value=False)),
                    patch.object(transcode_mod, "parse", AsyncMock(return_value=("ladder_out.mkv", "Ladder Src"))),
                    patch.object(
                        transcode_mod,
                        "safe_join_under",
                        side_effect=lambda base, _fn: str(src_file) if base == "downloads" else str(out_file),
                    ),
                    patch.object(transcode_mod, "dynamicthumb", AsyncMock(return_value=("Ladder", None, None, None))),
                    patch.object(
                        transcode_mod,
                        "another",
                        AsyncMock(return_value=('ffmpeg -i "{}" -c:v libx264 -preset ultrafast "{}" -y', None, None)),
                    ),
                    patch.object(transcode_mod, "validate_input_file", AsyncMock(return_value=(True, None))),
                    patch.object(transcode_mod, "validate_output_file", AsyncMock(return_value=(True, None))),
                    patch.object(transcode_mod, "get_file_duration", AsyncMock(return_value=30.0)),
                    patch.object(
                        transcode_mod,
                        "probe_media_details",
                        AsyncMock(return_value={"width": 1280, "height": 720, "duration": 30.0}),
                    ),
                    patch.object(transcode_mod, "execute_encode_with_fallback", _fake_exec_encode),
                    patch.object(
                        transcode_mod,
                        "file_exists",
                        side_effect=lambda p: bool(p) and p != transcode_mod.mux_file and os.path.exists(p),
                    ),
                    patch.object(transcode_mod, "upload_to_all", _fake_upload_to_all),
                    patch.object(transcode_mod, "save2db", AsyncMock(return_value=True)),
                    patch.object(transcode_mod, "save2db_queue_and_batches", AsyncMock(return_value=True)),
                    patch("bot.utils.journal_utils.record_checkpoint"),
                    patch("bot.utils.journal_utils.clear_checkpoint"),
                ):
                    stack.enter_context(p)
                await transcode_mod.thing()
    finally:
        _bot.queue.clear()
        _bot.queue.update(orig_q)
        _bot.queue_meta.clear()
        _bot.queue_meta.update(orig_meta)
        _bot.batch_queue.clear()
        _bot.batch_queue.update(orig_batch)
        _bot.paused[:] = orig_paused

    assert len(encoded_outputs) == 2
    assert any("720p" in t for t in upload_titles)
    assert any("480p" in t for t in upload_titles)
    assert observed_delays.count(2) >= 1
    assert observed_delays.count(1) >= 1


@pytest.mark.asyncio
async def test_atomic_queue_and_batches_sqlite_rollback_on_failure(tmp_path, monkeypatch):
    """P1: Failed single-transaction SQLite write leaves BOTH SQLite and in-memory queue/batches unchanged."""
    db_path = tmp_path / "bot_state.sqlite3"
    orig_q = dict(_bot.queue)
    orig_meta = dict(_bot.queue_meta)
    orig_batch = dict(_bot.batch_queue)
    orig_paused = list(_bot.paused)
    orig_ver = _bot.queue_version

    q1 = (-10010, 1)
    q2 = (-10010, 2)
    q3 = (-10010, 3)
    batch_obj = Qbit_c(count=2, flist=["ep1.mkv", "ep2.mkv"])
    initial_queue = {
        q1: ["active.mkv", (1, None), ("", "", ("tg", "None"), None, (True, None))],
        q2: ["Batch.Show", (1, None), ("", "", ("tg", "Batch."), None, (True, None))],
        q3: ["third.mkv", (1, None), ("", "", ("tg", "None"), None, (True, None))],
    }
    initial_meta = {q2: {"preset": "fast720"}, q3: {"preset": "fast720"}}
    initial_batches = {q2: [batch_obj, {0: 1, 1: None}]}

    monkeypatch.setattr(db_utils, "database", None)
    monkeypatch.setattr(local_db_utils, "local_qdb", str(tmp_path / ".local_queue.pkl"))
    monkeypatch.setattr(local_db_utils, "local_qdb2", str(tmp_path / ".local_bqueue.pkl"))
    monkeypatch.setattr(local_db_utils, "local_qmdb", str(tmp_path / ".local_qmeta.pkl"))
    monkeypatch.setattr(local_db_utils, "local_udb", str(tmp_path / ".t_users.pkl"))
    monkeypatch.setattr(local_db_utils, "local_rdb", str(tmp_path / ".local_rssdb.pkl"))
    monkeypatch.setattr(local_db_utils, "local_hdb", str(tmp_path / ".encode_history.pkl"))
    monkeypatch.setattr(local_db_utils, "local_cdb", str(tmp_path / ".crf.pkl"))
    monkeypatch.setattr(local_db_utils, "local_tdb", str(tmp_path / ".thumb_override.pkl"))

    local_db_utils.close_local_db()
    state = local_db_utils.init_local_db(db_path)
    state.write(queue=initial_queue, queue_meta=initial_meta, batches=initial_batches)

    _bot.paused.clear()
    _bot.queue.clear()
    _bot.queue.update(initial_queue)
    _bot.queue_meta.clear()
    _bot.queue_meta.update(initial_meta)
    _bot.batch_queue.clear()
    _bot.batch_queue.update({q2: [batch_obj, {0: 1, 1: None}]})

    orig_replace = state._replace

    def _fail_on_batches(name, data):
        if name == "batches":
            raise RuntimeError("injected batches failure inside BEGIN IMMEDIATE")
        return orig_replace(name, data)

    monkeypatch.setattr(state, "_replace", _fail_on_batches)

    token = "atomic-test-token"
    headers = {"Authorization": f"Bearer {token}"}
    app = create_app(token)
    try:
        async with TestClient(TestServer(app)) as client:
            res_rm = await dashboard_post(client,
                "/api/queue/remove",
                headers=headers,
                json={"id": web_api.identity(q2), "revision": _bot.queue_version},
            )
            assert res_rm.status == 503
            # In-memory unchanged
            assert list(_bot.queue.keys()) == [q1, q2, q3]
            assert _bot.queue_meta == initial_meta
            assert q2 in _bot.batch_queue and _bot.batch_queue[q2][1] == {0: 1, 1: None}
            # On-disk SQLite rolled back atomically (queue NOT updated without batches)
            assert list(state.read("queue").keys()) == [q1, q2, q3]
            assert state.read("queue_meta") == initial_meta
            assert q2 in state.read("batches")

            res_clr = await dashboard_post(client,
                "/api/queue/clear_idle",
                headers=headers,
                json={"confirm": True, "revision": _bot.queue_version},
            )
            assert res_clr.status == 503
            assert list(_bot.queue.keys()) == [q1, q2, q3]
            assert list(state.read("queue").keys()) == [q1, q2, q3]
            assert q2 in _bot.batch_queue and q2 in state.read("batches")

        # backup_utils.restore_backup_payload also rolls back atomically on SQLite failure
        payload = {
            "schema": backup_utils.BACKUP_SCHEMA_NAME,
            "version": 1,
            "queue": [
                {
                    "queue_id": [-10010, 9],
                    "queue_id_is_tuple": True,
                    "entry": ["new.mkv", [1, None], ["", "", ["tg", "None"], None, [True, None]]],
                    "meta": {"file_unique_id": "UID_9"},
                }
            ],
            "batch_queue": [
                {
                    "queue_id": [-10010, 9],
                    "queue_id_is_tuple": True,
                    "name": "B9",
                    "hash": "h9",
                    "count": 1,
                    "file_list": ["b9.mkv"],
                    "selection": {"0": 1},
                }
            ],
        }
        with pytest.raises(RuntimeError, match="unable to persist queue and batch queue state"):
            await backup_utils.restore_backup_payload(
                payload,
                mode="replace",
                presets_path=str(tmp_path / "p.json"),
                autorules_path=str(tmp_path / "a.json"),
                settings_path=str(tmp_path / "s.json"),
                persist_db=True,
            )
        assert list(_bot.queue.keys()) == [q1, q2, q3]
        assert list(state.read("queue").keys()) == [q1, q2, q3]
        assert list(state.read("batches").keys()) == [q2]
    finally:
        local_db_utils.close_local_db()
        _bot.queue.clear()
        _bot.queue.update(orig_q)
        _bot.queue_meta.clear()
        _bot.queue_meta.update(orig_meta)
        _bot.batch_queue.clear()
        _bot.batch_queue.update(orig_batch)
        _bot.paused[:] = orig_paused
        _bot.queue_version = orig_ver


@pytest.mark.asyncio
async def test_split_video_retry_resumes_at_part2_and_cleans_split_dir(tmp_path, monkeypatch):
    """P2: Transient failure on Part 2 resumes directly at Part 2 without re-splitting or re-uploading Part 1."""
    big_file = tmp_path / "big_movie.mkv"
    big_file.write_bytes(b"X" * 2048)
    split_calls = 0
    created_dirs: list[str] = []

    async def _fake_split(_src, dst_dir):
        nonlocal split_calls
        split_calls += 1
        created_dirs.append(dst_dir)
        os.makedirs(dst_dir, exist_ok=True)
        p1 = os.path.join(dst_dir, "part1.mkv")
        p2 = os.path.join(dst_dir, "part2.mkv")
        with open(p1, "wb") as fh:
            fh.write(b"1" * 600)
        with open(p2, "wb") as fh:
            fh.write(b"2" * 600)
        return [p1, p2]

    uploaded_parts: list[str] = []
    reply_targets: list[object] = []
    part2_attempts = 0
    msg_part1 = SimpleNamespace(id=501, reply_video=AsyncMock())
    msg_part2 = SimpleNamespace(id=502, reply_video=AsyncMock())
    root_msg = SimpleNamespace(id=1)

    class _FakeUploader:
        def __init__(self, *_a):
            self.is_cancelled = False
            self.upload_error = None
            self.upload_retryable = True
            self.part_label = None

        async def start(self, _chat_id, path, _reply_msg, _thumb, _cap, target_msg, **_kw):
            nonlocal part2_attempts
            name = os.path.basename(path)
            uploaded_parts.append(name)
            reply_targets.append(target_msg)
            if name == "part1.mkv":
                return msg_part1
            part2_attempts += 1
            if part2_attempts == 1:
                self.upload_error = "transient network reset"
                self.upload_retryable = True
                return None
            return msg_part2

    coord_mod._SPLIT_UPLOAD_STATES.clear()
    monkeypatch.setattr(_bot, "auto_split_2gb", True)
    monkeypatch.setattr(sample_utils, "TG_BOT_SPLIT_THRESHOLD_BYTES", 1000)
    monkeypatch.setattr(sample_utils, "split_file_for_telegram_limit", _fake_split)
    monkeypatch.setattr(coord_mod, "TelegramUploader", _FakeUploader)
    monkeypatch.setattr(coord_mod.pyro, "get_messages", AsyncMock(return_value=msg_part1))

    try:
        # Attempt 1: Part 1 succeeds, Part 2 fails transiently -> split_dir retained for resume
        res1 = await coord_mod._upload_telegram(
            str(big_file), 123, None, "", "Cap", root_msg, 1, "split_job_retry"
        )
        assert res1.success is False
        assert res1.retryable is True
        assert uploaded_parts == ["part1.mkv", "part2.mkv"]
        assert split_calls == 1
        assert os.path.isdir(created_dirs[0])

        # Attempt 2: Skips Part 1, chains reply onto msg_part1, uploads ONLY Part 2, cleans up split_dir
        res2 = await coord_mod._upload_telegram(
            str(big_file), 123, None, "", "Cap", root_msg, 1, "split_job_retry"
        )
        assert res2.success is True
        assert res2.part_count == 2
        assert res2.messages == [msg_part1, msg_part2]
        assert split_calls == 1
        assert uploaded_parts.count("part1.mkv") == 1
        assert uploaded_parts.count("part2.mkv") == 2
        assert reply_targets[0] is root_msg
        assert reply_targets[1] is msg_part1
        assert reply_targets[2] is msg_part1
        assert not os.path.exists(created_dirs[0])
        assert not coord_mod._SPLIT_UPLOAD_STATES

        # Exhaustion cleanup helper removes preserved split_dir when retries run out
        part2_attempts = 0
        uploaded_parts.clear()
        res_exh = await coord_mod._upload_telegram(
            str(big_file), 123, None, "", "Cap", root_msg, 1, "split_job_exhaust"
        )
        assert res_exh.success is False and res_exh.retryable is True
        assert os.path.isdir(created_dirs[1])
        await coord_mod.cleanup_split_upload_state("split_job_exhaust", str(big_file), 123)
        assert not os.path.exists(created_dirs[1])
        assert not coord_mod._SPLIT_UPLOAD_STATES
    finally:
        coord_mod._SPLIT_UPLOAD_STATES.clear()


@pytest.mark.asyncio
@pytest.mark.parametrize("failed_store", ["queue_and_batches", "job_timelines"])
async def test_shutdown_flush_state_logs_error_when_store_save_returns_false(monkeypatch, failed_store):
    """Shutdown reports a failed queue or enabled timeline store flush."""
    orig_term = after_mod._terminating
    orig_qw = after_mod._queue_worker_task
    orig_flag = after_mod._shutdown_flush_failed
    orig_shut = _bot.shutting_down
    orig_bg = list(bot_utils._BACKGROUND_TASKS)

    after_mod._terminating = False
    after_mod._queue_worker_task = None

    async def _fake_save_both(*_a, **_kw):
        return failed_store != "queue_and_batches"

    timeline_flush = MagicMock(return_value=False)
    err_mock = MagicMock()
    try:
        with ExitStack() as stack:
            for p in (
                patch.object(after_mod, "cancel_prefetch"),
                patch.object(after_mod, "cancel_background_tasks", AsyncMock(return_value=0)),
                patch.object(after_mod.tele, "send_message", AsyncMock()),
                patch.object(after_mod.pyro, "stop", AsyncMock()),
                patch.object(after_mod.tele, "disconnect", AsyncMock()),
                patch.object(after_mod.LOGS, "error", err_mock),
                patch("bot.utils.db_utils.save2db_queue_and_batches", _fake_save_both),
                patch("bot.utils.job_timeline.is_enabled", return_value=failed_store == "job_timelines"),
                patch("bot.utils.job_timeline.flush", timeline_flush),
                patch("bot.utils.db_utils.save2db2", AsyncMock(return_value=True)),
                patch("bot.utils.db_utils.flush_mongo_mirrors", AsyncMock(return_value=None)),
                patch("bot.workers.handlers.settings.save_settings_store", MagicMock()),
            ):
                stack.enter_context(p)
            await after_mod.on_termination(exit_process=False, send_goodbye=False)

        assert timeline_flush.call_count == int(failed_store == "job_timelines")
        assert after_mod._shutdown_flush_failed is True
        assert getattr(_bot, "shutdown_flush_failed", False) is True
        assert any(
            "failed to flush" in str(call.args[0])
            and len(call.args) >= 3
            and call.args[1] == failed_store
            and call.args[2] is False
            for call in err_mock.call_args_list
        )
    finally:
        for t in list(bot_utils._BACKGROUND_TASKS):
            if t not in orig_bg and isinstance(t, asyncio.Task) and not t.done():
                t.cancel()
        after_mod._terminating = orig_term
        after_mod._queue_worker_task = orig_qw
        after_mod._shutdown_flush_failed = orig_flag
        _bot.shutting_down = orig_shut
        _bot.shutdown_flush_failed = orig_flag


@pytest.mark.asyncio
async def test_download_cancelled_during_transient_retry_forces_unregister_in_comp_mode(
    tmp_path, monkeypatch
):
    """P3: COMP_MODE=True must still unregister cancelled downloads on transient error and backoff."""
    monkeypatch.setattr(conf, "COMP_MODE", True)
    dl_dir = tmp_path / "dl"
    dl_dir.mkdir()

    # Case A: cancelled immediately when transient TimeoutError is raised
    dl_a = Downloader(sender=1, _id="dl_cancel_err", dl_info=True, folder=str(dl_dir))
    monkeypatch.setattr(dl_a, "log_download", AsyncMock())
    monkeypatch.setattr(dl_a, "clean_download", AsyncMock())
    monkeypatch.setattr(
        "bot.workers.downloaders.download.validate_pyrogram_media",
        lambda _t: (True, "video", None),
    )

    async def _cancel_and_raise(*_a, **_kw):
        dl_a.is_cancelled = True
        raise TimeoutError("conn dropped")

    monkeypatch.setattr(
        "bot.workers.downloaders.download.pyro.download_media",
        AsyncMock(side_effect=_cancel_and_raise),
    )
    msg_a = SimpleNamespace(id=10, media=True)

    res_a = await dl_a.start("clip_a.mkv", None, message=msg_a)
    assert res_a is None
    assert bot_utils.decode("dl_cancel_err") is None

    # Case B: cancelled while sleeping in transient retry backoff
    dl_b = Downloader(sender=1, _id="dl_cancel_backoff", dl_info=True, folder=str(dl_dir))
    monkeypatch.setattr(dl_b, "log_download", AsyncMock())
    monkeypatch.setattr(dl_b, "clean_download", AsyncMock())
    monkeypatch.setattr(
        "bot.workers.downloaders.download.pyro.download_media",
        AsyncMock(side_effect=TimeoutError("temporary timeout")),
    )

    async def _cancel_during_sleep(_secs):
        dl_b.is_cancelled = True

    monkeypatch.setattr("bot.workers.downloaders.download.asyncio.sleep", _cancel_during_sleep)
    msg_b = SimpleNamespace(id=11, media=True)
    res_b = await dl_b.start("clip_b.mkv", None, message=msg_b)
    assert res_b is None
    assert bot_utils.decode("dl_cancel_backoff") is None


@pytest.mark.asyncio
async def test_loop_bound_lock_contextvar_ownership_across_child_task(tmp_path, monkeypatch):
    """_LoopBoundLock tracks ownership strictly by current_task() so child tasks cannot inherit ownership."""
    lock = _LoopBoundLock()
    entered_lock = asyncio.Event()
    sibling_owned: list[bool] = []

    async def _sibling_check():
        await entered_lock.wait()
        sibling_owned.append(lock.owned_by_current_task())

    sib = asyncio.create_task(_sibling_check())
    await asyncio.sleep(0)

    async def _child_check():
        return lock.owned_by_current_task()

    async with lock:
        entered_lock.set()
        assert lock.owned_by_current_task() is True
        # Spawned child tasks inheriting Context must NOT falsely claim lock ownership
        child_owned = await asyncio.create_task(_child_check())
        assert child_owned is False
        # Sibling created before acquiring lock must NOT appear to own it while held
        await sib
        assert sibling_owned == [False]

    assert lock.owned_by_current_task() is False

    # End-to-end smoke check with real queue_lock + wait_for(save2db)
    monkeypatch.setattr(db_utils, "database", None)
    monkeypatch.setattr(local_db_utils, "local_qdb", str(tmp_path / "q.pkl"))
    monkeypatch.setattr(local_db_utils, "local_qdb2", str(tmp_path / "b.pkl"))
    async with queue_lock:
        async with asyncio.timeout(2.0):
            assert await db_utils.save2db("queue") is True
