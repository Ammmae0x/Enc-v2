"""Bundle 1 regression & integration tests: Persistence, Shutdown, and Lifecycle Hardening."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import pickle
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import requests

import bot as bot_pkg
from bot.config import _bot, conf
from bot.startup import after as after_mod
from bot.startup import before as before_mod
from bot.utils import backup_utils, bot_utils, db_utils, local_db_utils, os_utils
from bot.workers.auto import pipeline as pipeline_mod
from bot.workers.auto import schedule as schedule_mod
from bot.workers.auto import transcode
from bot.workers.encoders import encode as encode_mod
from bot.workers.handlers import manage as manage_mod
from bot.workers.handlers import media_tools as media_tools_mod
from bot.workers.handlers import queue as queue_handler_mod
from bot.workers.handlers import settings as settings_mod


def _make_owner_event(reply_msg=None, *, is_private: bool = True):
    owner_id = int(str(conf.OWNER).split()[0])
    ev = MagicMock()
    ev.sender_id = owner_id
    ev.chat_id = owner_id
    ev.is_private = is_private
    ev.is_reply = reply_msg is not None
    ev.reply = AsyncMock()
    ev.delete = AsyncMock()
    ev.get_reply_message = AsyncMock(return_value=reply_msg)
    return ev


def _make_queue_entry(name: str, msg_id: int = 101):
    owner_id = int(str(conf.OWNER).split()[0])
    return [
        name,
        (owner_id, MagicMock(id=msg_id, media=True, empty=False)),
        ("v1", "norm", ("tg", "None"), None, (False, None)),
    ]


# ======================================================================
# F1: Shutdown behavior (<7.5s budget), queue/dl preservation, no OOM retry
# ======================================================================


@pytest.mark.asyncio
@pytest.mark.parametrize("killed_rc", [-15, -9])
async def test_f1_on_termination_cancels_stage2_preserves_queue_and_dl_no_oom_retry(
    tmp_path, monkeypatch, killed_rc
):
    """F1: on_termination(exit_process=False) stops active Stage 2 encoder, cancels queue_worker,
    preserves q2 in _bot.queue + dl on disk, never records failed_jobs, and never spawns OOM retry."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "downloads").mkdir()
    (tmp_path / "encode").mkdir()
    (tmp_path / "ffmpeg.txt").write_text("ffmpeg -i {} -c:v libx265 {}\n", encoding="utf-8")

    dl_file = tmp_path / "downloads" / "episode_02.mkv"
    out_file = tmp_path / "encode" / "episode_02_out.mkv"
    dl_file.write_bytes(b"SOURCE_VIDEO_BYTES" * 128)
    out_file.write_bytes(b"PARTIAL_OUT" * 32)

    q2 = (-1001, 202)
    _bot.queue.clear()
    _bot.queue[q2] = _make_queue_entry("episode_02.mkv", msg_id=202)
    _bot.quiet_mode = True
    _bot.failed_jobs.clear()

    enc_started = asyncio.Event()
    enc_instances: list[object] = []
    # The real shutdown timer starts after the encoder has entered Stage 2.
    # Only virtualize the unrelated initial queue-stability delay, leaving
    # every sleep after the encoder starts (and all shutdown deadlines) real.
    real_sleep = asyncio.sleep
    admission_delays = []

    async def fixture_sleep(delay, *args, **kwargs):
        if delay == 2 and not enc_started.is_set():
            admission_delays.append(delay)
            delay = 0
        return await real_sleep(delay, *args, **kwargs)

    monkeypatch.setattr(transcode, "asyncio", SimpleNamespace(**{**vars(asyncio), "sleep": fixture_sleep}))

    class _MockStage2Encoder:
        def __init__(self, *args, **kwargs):
            self.enc_id = kwargs.get("_id") or (args[0] if args else None) or "-1001:202"
            self.log_enc_id = None
            self.process = None
            self._killed_by_watchdog = False
            self._stall_action = None
            self._shutdown_aborted = False
            self._progress_state = None
            self._stderr_lines = ["Cannot allocate memory", "Killed"]
            self._done_ev = asyncio.Event()
            self._oom_fallback_used = False
            enc_instances.append(self)

        @property
        def is_cancelled(self) -> bool:
            return bool(self._shutdown_aborted)

        def get_stderr_text(self) -> str:
            return "\n".join(self._stderr_lines)

        async def start(self, _cmd):
            self.process = SimpleNamespace(pid=424242, returncode=None)
            encode_mod.register_encoder(self.enc_id, self)
            enc_started.set()

        async def await_completion(self):
            try:
                await self._done_ev.wait()
                return b"", "\n".join(self._stderr_lines).encode("utf-8")
            except asyncio.CancelledError:
                await self._force_kill(grace_timeout=2.5)
                raise
            finally:
                encode_mod.unregister_encoder(self.enc_id)

        async def _force_kill(self, grace_timeout: float = 2.5):
            if getattr(_bot, "shutting_down", False):
                self._shutdown_aborted = True
            if self.process is not None and self.process.returncode is None:
                self.process.returncode = killed_rc
            self._done_ev.set()

        async def callback(self, *args, **kwargs):
            return None

    dl_obj = MagicMock(
        path=str(dl_file),
        is_cancelled=False,
        download_error=None,
        dl_info=False,
        start=AsyncMock(return_value=str(dl_file)),
        un_register=MagicMock(),
        clean_download=AsyncMock(),
    )

    orig_term = after_mod._terminating
    orig_qw = after_mod._queue_worker_task
    orig_bg = list(bot_utils._BACKGROUND_TASKS)
    after_mod._terminating = False
    after_mod._queue_worker_task = None
    m_save2db = AsyncMock()
    m_save_settings = MagicMock()

    try:
        with ExitStack() as stack:
            for p in (
                patch.object(transcode, "get_disk_guard_status", return_value={"ok": True, "free_gb": 50.0}),
                patch.object(transcode.tg_gate, "get_cached_user", AsyncMock(return_value=SimpleNamespace(first_name="Owner"))),
                patch.object(transcode.tg_gate, "send_status_message", AsyncMock(return_value=None)),
                patch.object(transcode.tg_gate, "execute", AsyncMock(return_value=None)),
                patch.object(transcode, "edit_message", AsyncMock()),
                patch.object(transcode, "downloader", return_value=dl_obj),
                patch.object(transcode, "cache_dl", AsyncMock(return_value=False)),
                patch.object(transcode, "parse", AsyncMock(return_value=("episode_02_out.mkv", "Episode 02"))),
                patch.object(transcode, "safe_join_under", side_effect=[str(dl_file), str(out_file)]),
                patch.object(transcode, "dynamicthumb", AsyncMock(return_value=("Episode", "02", "1", None))),
                patch.object(transcode, "another", AsyncMock(return_value=("ffmpeg -i {} -c:v libx265 {}", None, None))),
                patch.object(transcode, "validate_input_file", AsyncMock(return_value=(True, None))),
                patch.object(transcode, "get_file_duration", AsyncMock(return_value=120.0)),
                patch.object(transcode, "probe_media_details", AsyncMock(return_value={"width": 1280, "height": 720})),
                patch.object(transcode, "encoder", _MockStage2Encoder),
                patch.object(transcode, "file_exists", side_effect=lambda p: p != transcode.mux_file and os.path.exists(p)),
                patch.object(transcode, "save2db", m_save2db),
                patch.object(after_mod, "cancel_prefetch"),
                patch.object(after_mod, "cancel_background_tasks", AsyncMock(return_value=0)),
                patch.object(after_mod.tele, "send_message", AsyncMock()),
                patch.object(after_mod.pyro, "stop", AsyncMock()),
                patch.object(after_mod.tele, "disconnect", AsyncMock()),
                patch("bot.utils.db_utils.save2db", m_save2db),
                patch("bot.workers.handlers.settings.save_settings_store", m_save_settings),
            ):
                stack.enter_context(p)

            qw_task = bot_utils.track_background_task(after_mod.something(), name="queue_worker")
            after_mod._queue_worker_task = qw_task
            await asyncio.wait_for(enc_started.wait(), timeout=3.0)

            import time

            t0 = time.monotonic()
            await after_mod.on_termination(exit_process=False)
            elapsed = time.monotonic() - t0

        assert elapsed < 7.5
        assert admission_delays == [2]
        assert qw_task.done()
        assert len(enc_instances) == 1, "No OOM/HW fallback retry Encoder may be spawned during shutdown!"
        assert enc_instances[0].is_cancelled is True
        assert q2 in _bot.queue, "Interrupted Stage 2 job must remain in _bot.queue"
        assert q2 not in _bot.failed_jobs, "Shutdown-aborted job must NOT enter _bot.failed_jobs"
        assert dl_file.exists(), "Downloaded source file must be preserved on shutdown"
        dl_obj.clean_download.assert_not_awaited()
    finally:
        for t in list(bot_utils._BACKGROUND_TASKS):
            if t not in orig_bg and isinstance(t, asyncio.Task) and not t.done():
                t.cancel()
        encode_mod._ACTIVE_ENCODERS.clear()
        after_mod._terminating = orig_term
        after_mod._queue_worker_task = orig_qw


@pytest.mark.asyncio
async def test_f1_execute_encode_with_fallback_skips_oom_retry_when_shutting_down(tmp_path):
    """F1: Even when await_completion returns rc=-9 with OOM stderr during shutdown, no OOM retry spawns."""
    _bot.shutting_down = True
    out_file = tmp_path / "out.mkv"
    out_file.write_bytes(b"partial")
    runs: list[list[str]] = []

    class _ShutdownKilledEncoder:
        def __init__(self, *args, **kwargs):
            self.process = SimpleNamespace(pid=99, returncode=-9)
            self._killed_by_watchdog = False
            self._stall_action = None
            self.is_cancelled = False
            self._progress_state = None

        def get_stderr_text(self) -> str:
            return "Cannot allocate memory\nKilled"

        async def start(self, cmd):
            runs.append(list(cmd))

        async def await_completion(self):
            return b"", b"Cannot allocate memory\nKilled"

        async def callback(self, *args, **kwargs):
            return None

    with patch.object(transcode, "encoder", _ShutdownKilledEncoder):
        enc, _, _, _, hw_used = await transcode.execute_encode_with_fallback(
            cmd=["ffmpeg", "-i", "in.mkv", str(out_file)],
            dl="in.mkv",
            out=str(out_file),
            enc_id="-1001:9",
            sender=None,
            sender_id=123,
            msg_t=None,
            op=None,
            input_duration=60.0,
            stime=0.0,
        )

    assert len(runs) == 1
    assert hw_used is False
    assert getattr(enc, "_oom_fallback_used", False) is False


# ======================================================================
# F9 + F10: Write coalescing / latest-wins + Mongo mirror tracking & flush
# ======================================================================


@pytest.mark.asyncio
async def test_f9_save2db2_concurrent_latest_wins_behind_blocked_update_one(monkeypatch):
    """F9: 3 concurrent save2db2(snap_v1/2/3, 'settings') behind blocked update_one -> v3 wins."""
    monkeypatch.setattr(db_utils, "database", "mongodb://fake")
    monkeypatch.setattr(db_utils, "_db_write_locks", {})
    monkeypatch.setattr(db_utils, "_db_write_seq", {})
    monkeypatch.setattr(db_utils, "_db_written_seq", {})
    monkeypatch.setattr(db_utils, "_pending_write_data", {})

    first_started = asyncio.Event()
    release_first = asyncio.Event()
    written_snaps: list[dict] = []

    async def _fake_sync_to_async(fn, *args, **kwargs):
        # args = (_filter, {"$set": _update}, upsert=True)
        update_doc = args[1]["$set"]
        payload = pickle.loads(update_doc["settings"])
        if len(written_snaps) == 0:
            first_started.set()
            await release_first.wait()
        written_snaps.append(payload)

    fake_filterdb = SimpleNamespace(update_one=MagicMock())
    monkeypatch.setattr(db_utils, "filterdb", fake_filterdb)
    monkeypatch.setattr(db_utils, "sync_to_async", _fake_sync_to_async)

    snap_v1 = {"version": 1, "quiet_mode": False}
    snap_v2 = {"version": 2, "quiet_mode": True}
    snap_v3 = {"version": 3, "quiet_mode": False, "ffmpeg_nice": 5}

    t1 = asyncio.create_task(db_utils.save2db2(snap_v1, "settings"))
    await asyncio.wait_for(first_started.wait(), timeout=2.0)

    t2 = asyncio.create_task(db_utils.save2db2(snap_v2, "settings"))
    t3 = asyncio.create_task(db_utils.save2db2(snap_v3, "settings"))
    await asyncio.sleep(0)

    release_first.set()
    await asyncio.gather(t1, t2, t3)

    assert len(written_snaps) == 2
    assert written_snaps[0] == snap_v1
    assert written_snaps[-1] == snap_v3, f"Expected v3 to win, got {written_snaps}"


@pytest.mark.asyncio
async def test_f10_schedule_mongo_mirror_logs_error_and_on_termination_flushes_mirrors(
    tmp_path, monkeypatch
):
    """F10: schedule_mongo_mirror logs failures via LOGS.warning & on_termination awaits flush_mongo_mirrors."""
    monkeypatch.setattr(db_utils, "database", "mongodb://fake")
    monkeypatch.setattr(db_utils, "_PENDING_MIRRORS", set())

    # Part A: Failure in save2db2 is logged (never silently swallowed) and removed from _PENDING_MIRRORS
    warn_msgs: list[str] = []
    monkeypatch.setattr(db_utils.LOGS, "warning", lambda msg, *a, **kw: warn_msgs.append(str(msg)))

    with patch.object(db_utils, "save2db2", AsyncMock(side_effect=RuntimeError("mongo down"))):
        db_utils.schedule_mongo_mirror({"k": 1}, "settings")
        assert len(db_utils._PENDING_MIRRORS) == 1
        await db_utils.flush_mongo_mirrors(timeout=1.0)

    assert len(db_utils._PENDING_MIRRORS) == 0
    assert any("Mongo mirror failed for 'settings'" in m and "RuntimeError" in m for m in warn_msgs)

    # Part B: on_termination awaits flush_mongo_mirrors so in-flight mirror completes before shutdown finishes
    mirror_gate = asyncio.Event()
    mirror_finished = False

    async def _slow_save2db2(data, db):
        nonlocal mirror_finished
        await mirror_gate.wait()
        mirror_finished = True

    async def _release_soon():
        await asyncio.sleep(0.05)
        mirror_gate.set()

    orig_term = after_mod._terminating
    after_mod._terminating = False
    monkeypatch.setattr(settings_mod, "SETTINGS_FILE", str(tmp_path / ".settings.json"))

    try:
        with (
            patch.object(db_utils, "save2db2", side_effect=_slow_save2db2),
            patch.object(db_utils, "save2db", AsyncMock()),
            patch.object(after_mod, "kill_all_active_encoders", AsyncMock()),
            patch.object(after_mod, "cancel_prefetch"),
            patch.object(after_mod, "cancel_background_tasks", AsyncMock(return_value=0)),
            patch.object(after_mod.tele, "send_message", AsyncMock()),
            patch.object(after_mod.pyro, "stop", AsyncMock()),
            patch.object(after_mod.tele, "disconnect", AsyncMock()),
        ):
            db_utils.schedule_mongo_mirror({"a": 2}, "settings")
            releaser = asyncio.create_task(_release_soon())
            await after_mod.on_termination(exit_process=False)
            await releaser

        assert mirror_finished is True
        assert len(db_utils._PENDING_MIRRORS) == 0
    finally:
        after_mod._terminating = orig_term


# ======================================================================
# F2: _execute_clean_queue & _execute_clean_all active/in-flight protection
# ======================================================================


@pytest.mark.asyncio
async def test_f2_clean_queue_and_clean_all_preserve_active_and_sync_uids():
    """F2: _execute_clean_queue preserves Stage 2 einfo.queue_id + Stage 3 in_flight_qids and syncs UIDs;
    _execute_clean_all clears all and syncs UIDs."""
    q_s2 = (-1001, 10)
    q_s3 = (-1001, 20)
    q_pend = (-1001, 30)

    _bot.queue.clear()
    _bot.queue[q_s2] = _make_queue_entry("stage2.mkv", 10)
    _bot.queue[q_s3] = _make_queue_entry("stage3.mkv", 20)
    _bot.queue[q_pend] = _make_queue_entry("pending.mkv", 30)

    _bot.batch_queue.clear()
    _bot.batch_queue[q_s2] = {"active": True}
    _bot.batch_queue[q_s3] = {"active": True}
    _bot.batch_queue[q_pend] = {"active": False}

    _bot.queue_meta.clear()
    _bot.queue_meta[q_s2] = {"file_unique_id": "uid_s2"}
    _bot.queue_meta[q_s3] = {"file_unique_id": "uid_s3"}
    _bot.queue_meta[q_pend] = {"file_unique_id": "uid_pend"}

    _bot.job_map_overrides[f"{q_s2[0]}:{q_s2[1]}"] = {"preset": "fast"}
    _bot.job_map_overrides[f"{q_pend[0]}:{q_pend[1]}"] = {"preset": "slow"}
    transcode._job_attempts[q_s2] = 1
    transcode._job_attempts[q_pend] = 2

    transcode.einfo.queue_id = q_s2
    pipeline_mod.upload_pipeline._in_flight_qids.add(q_s3)
    queue_handler_mod.sync_active_queue_uids()
    assert set(queue_handler_mod._active_queue_uids.keys()) == {"uid_s2", "uid_s3", "uid_pend"}

    with (
        patch.object(manage_mod, "save2db_queue_and_batches", AsyncMock(return_value=True)),
        patch.object(manage_mod, "qclean", AsyncMock()),
        patch.object(manage_mod, "clean_all_aria2", AsyncMock()),
        patch.object(manage_mod, "clean_all_qb", AsyncMock()),
        patch("bot.workers.downloaders.dl_helpers.cancel_prefetch"),
    ):
        res_q = await manage_mod._execute_clean_queue()

        assert "active/in-flight preserved" in res_q
        assert q_s2 in _bot.queue and q_s3 in _bot.queue
        assert q_pend not in _bot.queue
        assert q_s2 in _bot.batch_queue and q_s3 in _bot.batch_queue and q_pend not in _bot.batch_queue
        assert q_s2 in _bot.queue_meta and q_s3 in _bot.queue_meta and q_pend not in _bot.queue_meta
        assert f"{q_s2[0]}:{q_s2[1]}" in _bot.job_map_overrides
        assert f"{q_pend[0]}:{q_pend[1]}" not in _bot.job_map_overrides
        assert q_s2 in transcode._job_attempts and q_pend not in transcode._job_attempts
        assert dict(queue_handler_mod._active_queue_uids) == {"uid_s2": q_s2, "uid_s3": q_s3}

        with patch.object(pipeline_mod.upload_pipeline, "cancel_all", AsyncMock()):
            res_all = await manage_mod._execute_clean_all()

        assert "Workspace Cleaned" in res_all
        assert len(_bot.queue) == 0
        assert len(_bot.batch_queue) == 0
        assert len(_bot.queue_meta) == 0
        assert len(_bot.job_map_overrides) == 0
        assert len(transcode._job_attempts) == 0
        assert len(queue_handler_mod._active_queue_uids) == 0


# ======================================================================
# F4: restore_backup_payload(..., mode="replace") snapshots inside queue_lock
# ======================================================================


@pytest.mark.asyncio
async def test_f4_restore_backup_replace_snapshots_in_flight_qids_inside_queue_lock():
    """F4: Concurrent Stage 2 -> Stage 3 handoff while queue_lock is held is protected in replace mode."""
    from bot import queue_lock

    q_handoff = (-1001, 404)
    q_restored = (-1001, 505)
    _bot.queue.clear()
    _bot.queue[q_handoff] = _make_queue_entry("handoff.mkv", 404)

    payload = {
        "schema": backup_utils.BACKUP_SCHEMA_NAME,
        "version": 1,
        "queue": [
            {
                "queue_id": [-1001, 505],
                "queue_id_is_tuple": True,
                "entry": ["restored.mkv", [123, None], ["", "", ["tg", "None"], None, [True, None]]],
            }
        ],
    }

    async with queue_lock:
        restore_task = asyncio.create_task(
            backup_utils.restore_backup_payload(payload, mode="replace", persist_db=False)
        )
        # Let restore_backup_payload run up to `async with queue_lock:`
        await asyncio.sleep(0.02)
        assert not restore_task.done()
        # Simulate Stage 2 -> Stage 3 handoff while queue_lock is held
        pipeline_mod.upload_pipeline._in_flight_qids.add(q_handoff)

    summary = await restore_task
    assert q_handoff in _bot.queue, "In-flight handoff job must not be wiped by mode='replace'"
    assert q_restored in _bot.queue
    assert summary["preserved_in_flight"] >= 1


# ======================================================================
# F41: Deletion sentinel clears conf.CUSTOM_RENAME & conf.FFMPEG2 on boot
# ======================================================================


@pytest.mark.asyncio
async def test_f41_deletion_sentinel_clears_env_overrides_on_boot_mongo_and_local(tmp_path, monkeypatch):
    """F41: save2db2(None, 'cus_rename'/'ffmpeg2') deletion sentinel prevents env resurrection on reboot."""
    # 1. MongoDB path
    mongo_docs: dict[str, dict] = {}

    class _FakeColl:
        def __init__(self, name: str):
            self.name = name

        def update_one(self, _filt, update, upsert=True):
            doc = mongo_docs.setdefault(self.name, {})
            doc.update(update.get("$set", {}))

        def find_one(self, _filt, proj):
            doc = mongo_docs.get(self.name, {})
            return {k: doc[k] for k in proj if k in doc}

    fake_filterdb = _FakeColl("filter")
    fake_ffmpegdb = _FakeColl("ffmpeg")

    monkeypatch.setattr(db_utils, "database", "mongodb://fake")
    monkeypatch.setattr(db_utils, "filterdb", fake_filterdb)
    monkeypatch.setattr(db_utils, "ffmpegdb", fake_ffmpegdb)
    monkeypatch.setattr(db_utils, "_db_write_locks", {})
    monkeypatch.setattr(db_utils, "_db_write_seq", {})
    monkeypatch.setattr(db_utils, "_db_written_seq", {})
    monkeypatch.setattr(db_utils, "_pending_write_data", {})
    monkeypatch.setattr(conf, "CUSTOM_RENAME", "EnvDefaultRename")
    monkeypatch.setattr(conf, "FFMPEG2", "-c:v libx265")

    await db_utils.save2db2(None, "cus_rename")
    await db_utils.save2db2(None, "ffmpeg2")

    # Simulate reboot seeding from env defaults before load_db()
    _bot.custom_rename = conf.CUSTOM_RENAME
    ff2_path = tmp_path / "ffmpeg2.txt"
    ff2_path.write_text(conf.FFMPEG2 + "\n", encoding="utf-8")

    before_mod.load_db(fake_filterdb, "cus_rename", None, "cust_r")
    before_mod.load_db(fake_ffmpegdb, "ffmpeg2", str(ff2_path))

    assert _bot.custom_rename is None
    assert not ff2_path.exists()

    # 2. Local DB path (no DATABASE_URL)
    monkeypatch.setattr(db_utils, "database", None)
    monkeypatch.setattr(db_utils, "_db_write_locks", {})
    monkeypatch.setattr(db_utils, "_db_write_seq", {})
    monkeypatch.setattr(db_utils, "_db_written_seq", {})
    monkeypatch.setattr(db_utils, "_pending_write_data", {})

    _bot.custom_rename = "EnvDefaultRename"
    await db_utils.save2db2(None, "cus_rename")

    # Simulate reboot resetting from env default before load_local_db()
    _bot.custom_rename = conf.CUSTOM_RENAME
    local_db_utils.load_local_db()
    assert _bot.custom_rename is None


# ======================================================================
# F43, F44, F45, F46, F48, F49
# ======================================================================


@pytest.mark.asyncio
async def test_f43_settings_import_replies_directly_to_settings_export(tmp_path, monkeypatch):
    """F43: Replying directly to `/settings export` output in `/settings import` parses the {...} JSON block."""
    monkeypatch.setattr(settings_mod, "SETTINGS_FILE", str(tmp_path / ".settings.json"))
    monkeypatch.setattr(bot_pkg, "parse_file", str(tmp_path / "NO_PARSE"))
    monkeypatch.setattr(bot_pkg, "caption_file", str(tmp_path / "NO_CAPTION"))

    orig_snap = settings_mod.snapshot_runtime_settings()
    try:
        settings_mod.update_runtime_setting("ffmpeg_nice", 15, persist=False)
        settings_mod.update_runtime_setting("auto_crop", True, persist=False)

        exported_texts: list[str] = []

        async def _capture_reply(event, text, **_kwargs):
            exported_texts.append(text)
            return SimpleNamespace(raw_text=text, text=text)

        ev_export = _make_owner_event()
        with (
            patch("bot.utils.db_utils.schedule_mongo_mirror"),
            patch("bot.workers.handlers.settings.reply_message", side_effect=_capture_reply),
        ):
            await settings_mod.settings_cmd(ev_export, "export")

        assert exported_texts
        export_raw = exported_texts[0]

        # Mutate live values away so import visibly restores them
        settings_mod.update_runtime_setting("ffmpeg_nice", 0, persist=False)
        settings_mod.update_runtime_setting("auto_crop", False, persist=False)

        # Simulate Telegram client's reply raw_text (HTML stripped, header + JSON + footer)
        plain_export = (
            export_raw.replace("<b>", "").replace("</b>", "")
            .replace("<pre><code>", "").replace("</code></pre>", "")
            .replace("<i>", "").replace("</i>", "")
            .replace("<code>", "").replace("</code>", "")
            .replace("&lt;", "<").replace("&gt;", ">")
        )
        rep_msg = SimpleNamespace(raw_text=plain_export, text=plain_export)
        ev_import = _make_owner_event(reply_msg=rep_msg)

        import_replies: list[str] = []
        with (
            patch("bot.utils.db_utils.schedule_mongo_mirror"),
            patch(
                "bot.workers.handlers.settings.reply_message",
                side_effect=lambda _e, txt, **_kw: import_replies.append(txt),
            ),
        ):
            await settings_mod.settings_cmd(ev_import, "import")

        assert import_replies and "Imported" in import_replies[0]
        assert _bot.ffmpeg_nice == 15
        assert _bot.auto_crop is True
    finally:
        settings_mod.apply_settings_dict(orig_snap, sync_runtime=False)


@pytest.mark.asyncio
async def test_settings_export_uses_document_when_compact_json_still_exceeds_limit(monkeypatch):
    # A future large settings schema must never silently truncate its export.
    snapshot = {"ffmpeg_nice": 15, "fixture_long_value": "x" * 5000}
    monkeypatch.setattr(settings_mod, "snapshot_runtime_settings", lambda: snapshot)
    event = _make_owner_event()
    exported = []

    async def capture_document(_text, *, file):
        assert file.name == "settings.json"
        exported.append(json.load(file))

    event.reply = AsyncMock(side_effect=capture_document)
    with patch("bot.workers.handlers.settings.reply_message", new=AsyncMock()) as inline:
        await settings_mod.settings_cmd(event, "export")
        inline.assert_not_awaited()
    assert exported == [snapshot]


@pytest.mark.asyncio
async def test_f44_digest_off_survives_reboot_when_env_daily_digest_time_set(tmp_path, monkeypatch):
    """F44: /digest off persists 'off' sentinel and prevents conf.DAILY_DIGEST_TIME resurrection on startup."""
    monkeypatch.setattr(settings_mod, "SETTINGS_FILE", str(tmp_path / ".settings.json"))
    monkeypatch.setattr(conf, "DAILY_DIGEST_TIME", "21:30")
    monkeypatch.setattr(schedule_mod, "_ensure_window_scheduler_started", lambda: None)

    orig_snap = settings_mod.snapshot_runtime_settings()
    orig_disabled = getattr(_bot, "digest_disabled", False)
    try:
        with patch("bot.utils.db_utils.schedule_mongo_mirror"):
            schedule_mod.configure_daily_digest("21:30", persist=True)
            ev = _make_owner_event()
            with patch("bot.workers.handlers.media_tools.reply_message", AsyncMock()):
                await media_tools_mod.digest_cmd(ev, "off", None)

        saved = json.loads((tmp_path / ".settings.json").read_text(encoding="utf-8"))
        assert saved["digest_time"] == "off"

        # Simulate reboot: reset live _bot flags and re-run startup init
        _bot.digest_time = ""
        _bot.digest_disabled = False
        called_cfg = []
        monkeypatch.setattr(
            schedule_mod,
            "configure_daily_digest",
            lambda *a, **kw: called_cfg.append((a, kw)),
        )

        settings_mod.init_settings_on_startup()
        schedule_mod.init_daily_digest_on_startup()

        assert _bot.digest_disabled is True
        assert _bot.digest_time == ""
        assert called_cfg == []
    finally:
        _bot.digest_disabled = orig_disabled
        settings_mod.apply_settings_dict(orig_snap, sync_runtime=False)


@pytest.mark.asyncio
async def test_f45_sample_auto_min_duration_survives_reboot(tmp_path, monkeypatch):
    """F45: `/sample -auto min 300` persists through settings store and survives reboot; `-1` resets."""
    monkeypatch.setattr(settings_mod, "SETTINGS_FILE", str(tmp_path / ".settings.json"))
    orig_snap = settings_mod.snapshot_runtime_settings()
    try:
        ev = _make_owner_event()
        with (
            patch("bot.utils.db_utils.schedule_mongo_mirror"),
            patch("bot.workers.handlers.media_tools.reply_message", AsyncMock()),
        ):
            await media_tools_mod.sample_cmd(ev, "-auto min 300", None)

        assert _bot.auto_sample_min_duration == 300
        saved = json.loads((tmp_path / ".settings.json").read_text(encoding="utf-8"))
        assert saved["auto_sample_min_duration"] == 300

        # Simulate reboot
        _bot.auto_sample_min_duration = None
        settings_mod.init_settings_on_startup()
        assert _bot.auto_sample_min_duration == 300

        # Reset via -auto min reset
        with (
            patch("bot.utils.db_utils.schedule_mongo_mirror"),
            patch("bot.workers.handlers.media_tools.reply_message", AsyncMock()),
        ):
            await media_tools_mod.sample_cmd(ev, "-auto min reset", None)
        _bot.auto_sample_min_duration = 300
        settings_mod.init_settings_on_startup()
        assert _bot.auto_sample_min_duration is None
    finally:
        settings_mod.apply_settings_dict(orig_snap, sync_runtime=False)


@pytest.mark.asyncio
async def test_f46_anilist_caption_version2_and_thumb_store_roundtrip(tmp_path, monkeypatch):
    """F46: use_anilist/use_caption/version2 persist via settings.json and thumb store mirrors/restores."""
    parse_marker = str(tmp_path / "NO_PARSE")
    caption_marker = str(tmp_path / "NO_CAPTION")
    thumb_src = tmp_path / "thumb_src.jpg"
    thumb_dst = tmp_path / "thumb_dst.jpg"

    monkeypatch.setattr(settings_mod, "SETTINGS_FILE", str(tmp_path / ".settings.json"))
    monkeypatch.setattr(bot_pkg, "parse_file", parse_marker)
    monkeypatch.setattr(bot_pkg, "caption_file", caption_marker)
    monkeypatch.setattr(manage_mod, "parse_file", parse_marker)
    monkeypatch.setattr(manage_mod, "caption_file", caption_marker)
    monkeypatch.setattr(manage_mod, "thumb", str(thumb_src))

    orig_snap = settings_mod.snapshot_runtime_settings()
    orig_v2 = list(getattr(_bot, "version2", []) or [])
    try:
        ev = _make_owner_event()
        with (
            patch("bot.utils.db_utils.schedule_mongo_mirror"),
            patch.object(manage_mod, "msg_sleep_delete", AsyncMock()),
        ):
            await manage_mod.discap(ev, "anilist off", None)
            await manage_mod.discap(ev, "caption off", None)
            await manage_mod.version2(ev, "2", None)

        assert os.path.isfile(parse_marker)
        assert os.path.isfile(caption_marker)
        assert list(_bot.version2) == ["2"]

        # Simulate fresh boot with markers missing & version2 empty
        os.remove(parse_marker)
        os.remove(caption_marker)
        _bot.version2.clear()
        settings_mod.init_settings_on_startup()

        assert os.path.isfile(parse_marker)
        assert os.path.isfile(caption_marker)
        assert list(_bot.version2) == ["2"]

        # Thumb store round-trip via schedule_mongo_mirror + load_db
        img_bytes = b"\xff\xd8\xff\xe0FAKE_JPEG_THUMBNAIL"
        thumb_src.write_bytes(img_bytes)
        mirrored: list[tuple[object, str]] = []
        monkeypatch.setattr(db_utils, "schedule_mongo_mirror", lambda d, db: mirrored.append((d, db)))

        assert db_utils.save_thumb_store(str(thumb_src)) is True
        assert len(mirrored) == 1 and mirrored[0][1] == "thumb"
        payload = mirrored[0][0]
        assert isinstance(payload, dict)
        assert base64.b64decode(payload["image_b64"]) == img_bytes

        # Simulate reboot load_db(..., var_type="thumb")
        fake_filterdb = SimpleNamespace(find_one=lambda *_a, **_kw: {"thumb": pickle.dumps(payload)})
        before_mod.load_db(fake_filterdb, "thumb", str(thumb_dst), "thumb")
        assert thumb_dst.read_bytes() == img_bytes

        # Deletion sentinel removes restored thumb
        db_utils.delete_thumb_store()
        assert mirrored[-1] == (local_db_utils.DELETED_OVERRIDE_SENTINEL, "thumb")
        fake_del_db = SimpleNamespace(
            find_one=lambda *_a, **_kw: {"thumb": pickle.dumps(local_db_utils.DELETED_OVERRIDE_SENTINEL)}
        )
        before_mod.load_db(fake_del_db, "thumb", str(thumb_dst), "thumb")
        assert not thumb_dst.exists()
    finally:
        _bot.version2[:] = orig_v2
        settings_mod.apply_settings_dict(orig_snap, sync_runtime=False)


def test_f48_create_api_token_handles_read_timeout_and_key_error(monkeypatch):
    """F48: create_api_token catches ReadTimeout and KeyError without crashing startup."""
    warn_logs: list[str] = []
    monkeypatch.setattr(bot_utils.LOGS, "warning", lambda msg, *a, **kw: warn_logs.append(str(msg)))
    monkeypatch.setattr(bot_utils.time, "sleep", lambda _s: None)

    calls = 0

    def _flaky_create_token(_name):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise requests.exceptions.ReadTimeout("telegraph timed out")
        raise KeyError("access_token")

    monkeypatch.setattr(bot_utils.tgp_client, "create_api_token", _flaky_create_token)
    rem = bot_utils.create_api_token(retries=2)
    assert rem == 0
    assert calls == 2
    assert len(warn_logs) == 1


@pytest.mark.asyncio
async def test_f49_re_x_uses_graceful_restart_drain_not_qclean(monkeypatch):
    """F49: os_utils.re_x calls graceful drain (on_termination + clean_inactive_workspace_dirs) instead of qclean."""
    order: list[str] = []

    async def _fake_on_term(exit_process=True):
        assert exit_process is False
        order.append("on_termination")

    def _fake_clean_inactive(preserve_journal=False):
        assert preserve_journal is True
        order.append("clean_inactive")

    def _fake_execl(*args):
        order.append(f"execl:{args}")

    m_qclean = AsyncMock()
    monkeypatch.setattr(os_utils, "qclean", m_qclean)
    monkeypatch.setattr(after_mod, "on_termination", _fake_on_term)
    monkeypatch.setattr(os_utils, "clean_inactive_workspace_dirs", _fake_clean_inactive)
    monkeypatch.setattr(os_utils.os, "execl", _fake_execl)

    await os_utils.re_x("restart", "123:456")

    m_qclean.assert_not_awaited()
    assert order[:2] == ["on_termination", "clean_inactive"]
    assert order[2].startswith("execl:")
