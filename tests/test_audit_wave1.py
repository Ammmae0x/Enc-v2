"""Deterministic offline regression tests for all 12 Wave-1 forensic audit fixes."""

from __future__ import annotations

import asyncio
import logging
import os
import pickle
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import bot.startup.after as after_mod
import bot.startup.before as before_mod
from bot import _bot
from bot.utils import (
    ani_utils,
    backup_utils,
    bot_utils,
    db_utils,
    job_timeline,
    local_db_utils,
    log_utils,
    preset_utils,
    public_http,
    queue_query,
    storyboard,
    workflow_engine,
    ytdlp_utils,
)
from bot.utils.sqlite_state import State
from bot.web import auth as auth_mod
from bot.workers.auto import pipeline as pipeline_mod
from bot.workers.auto import transcode as transcode_mod
from bot.workers.auto import transcode_prep
from bot.workers.handlers import manage as manage_mod
from bot.workers.handlers import manage_lifecycle
from bot.workers.uploaders import turbo as turbo_mod


# ======================================================================
# Group A: State Durability & Shutdown Persistence (P0-1, P1-4, P1-5, P1-6)
# ======================================================================


@pytest.mark.asyncio
async def test_p0_1_unhydrated_non_builtin_keys_block_writes_and_clear_on_success(monkeypatch):
    """P0-1: Failed non-BUILTIN_STORES MongoDB hydration blocks save2db*, schedule_mongo_mirror,
    and _flush_state(), and clears once hydration succeeds."""
    keys = ("queue", "queue_meta", "batches", "rss", "history", "settings", "t_users", "quarantine", "failed_jobs")
    monkeypatch.setattr(db_utils, "database", "mongodb://fake")
    monkeypatch.setattr(before_mod.conf, "DATABASE_URL", "mongodb://fake")
    monkeypatch.setattr(after_mod.conf, "DATABASE_URL", "mongodb://fake")
    monkeypatch.setattr(db_utils, "_PENDING_MIRRORS", set())

    class _FailCollection:
        def find_one(self, *args, **kwargs):
            raise RuntimeError("mongo timeout")

    class _EmptyOkCollection:
        def find_one(self, *args, **kwargs):
            return {}

    try:
        for k in keys:
            local_db_utils.mark_store_hydrated(k)
            before_mod.load_db(_FailCollection(), k, {}, "dict")
            assert local_db_utils.is_store_unhydrated(k) is True

        # save2db, save2db_queue_and_batches, save2db2 must refuse writes to unhydrated keys.
        assert await db_utils.save2db("queue") is False
        assert await db_utils.save2db("batches") is False
        assert await db_utils.save2db_queue_and_batches() is False
        assert await db_utils.save2db2({"a": 1}, "rss") is False
        assert await db_utils.save2db2({"h": 1}, "history") is False
        assert await db_utils.save2db2(False) is False

        with patch.object(db_utils, "save2db2", AsyncMock()) as mock_s2:
            db_utils.schedule_mongo_mirror({"x": 1}, "settings")
            assert len(db_utils._PENDING_MIRRORS) == 0
            mock_s2.assert_not_awaited()

        # Verify corrupt payload also marks unhydrated.
        local_db_utils.mark_store_hydrated("rss")
        class _BadPickleCollection:
            def find_one(self, *args, **kwargs):
                return {"rss": b"not-a-valid-pickle"}

        before_mod.load_db(_BadPickleCollection(), "rss", {}, "dict")
        assert local_db_utils.is_store_unhydrated("rss") is True

        # Verify non-dict payload on var_type="dict" marks unhydrated.
        class _WrongTypeCollection:
            def find_one(self, *args, **kwargs):
                return {"history": pickle.dumps(["unexpected-list"])}

        before_mod.load_db(_WrongTypeCollection(), "history", {}, "dict")
        assert local_db_utils.is_store_unhydrated("history") is True

        # Shutdown flush must skip all unhydrated stores.
        orig_term = after_mod._terminating
        after_mod._terminating = False
        monkeypatch.setattr(_bot, "quarantine", {}, raising=False)
        monkeypatch.setattr(_bot, "failed_jobs", [], raising=False)
        save_settings_mock = MagicMock(return_value=True)
        q_commit_mock = MagicMock(return_value=True)
        fj_mock = MagicMock(return_value=True)
        try:
            with (
                patch("bot.workers.handlers.settings.save_settings_store", save_settings_mock),
                patch("bot.utils.quarantine_utils.commit", q_commit_mock),
                patch("bot.workers.auto.transcode.persist_failed_jobs", fj_mock),
                patch.object(db_utils, "save2db_queue_and_batches", AsyncMock(return_value=True)) as m_qb,
                patch.object(db_utils, "save2db2", AsyncMock(return_value=True)) as m_s2,
                patch.object(db_utils, "flush_mongo_mirrors", AsyncMock(return_value=True)),
                patch.object(after_mod, "kill_all_active_encoders", AsyncMock()),
                patch.object(after_mod, "cancel_prefetch"),
                patch.object(after_mod, "cancel_background_tasks", AsyncMock(return_value=0)),
                patch.object(after_mod.tele, "send_message", AsyncMock()),
                patch.object(after_mod.pyro, "stop", AsyncMock()),
                patch.object(after_mod.tele, "disconnect", AsyncMock()),
            ):
                await after_mod.on_termination(exit_process=False)
                save_settings_mock.assert_not_called()
                q_commit_mock.assert_not_called()
                fj_mock.assert_not_called()
                m_qb.assert_not_awaited()
                m_s2.assert_not_awaited()
        finally:
            after_mod._terminating = orig_term

        # Successful hydration clears every unhydrated mark.
        for k in keys:
            before_mod.load_db(_EmptyOkCollection(), k, {}, "dict")
            assert local_db_utils.is_store_unhydrated(k) is False
    finally:
        for k in keys:
            local_db_utils.mark_store_hydrated(k)


def test_p0_1_boot_prune_skipped_when_queue_unhydrated():
    """P0-1: Boot checkpoint pruning guard in bot/startup/before.py skips pruning when queue is unhydrated."""
    from pathlib import Path

    src = Path(before_mod.__file__).read_text(encoding="utf-8")
    assert 'if conf.DATABASE_URL and _j_lcl.is_store_unhydrated("queue"):' in src

    # Execute the exact guard block with queue marked unhydrated.
    start = src.index("try:\n    from bot.utils import local_db_utils as _j_lcl")
    end = src.index("except Exception as _j_exc:", start)
    block = src[start:end] + "except Exception as _j_exc:\n    raise\n"

    prune_mock = MagicMock(return_value=3)
    try:
        local_db_utils.mark_store_unhydrated("queue")
        with (
            patch("bot.utils.journal_utils.prune_orphaned_checkpoints", prune_mock),
            patch("bot.utils.queue_utils.get_protected_qids", return_value=set()),
        ):
            exec(
                compile(block, "before_prune_guard", "exec"),
                {"conf": SimpleNamespace(DATABASE_URL="mongodb://fake"), "_bot": _bot, "LOGS": MagicMock()},
            )
        prune_mock.assert_not_called()

        local_db_utils.mark_store_hydrated("queue")
        with (
            patch("bot.utils.journal_utils.prune_orphaned_checkpoints", prune_mock),
            patch("bot.utils.queue_utils.get_protected_qids", return_value=set()),
        ):
            exec(
                compile(block, "before_prune_guard", "exec"),
                {"conf": SimpleNamespace(DATABASE_URL="mongodb://fake"), "_bot": _bot, "LOGS": MagicMock()},
            )
        prune_mock.assert_called_once()
    finally:
        local_db_utils.mark_store_hydrated("queue")


@pytest.mark.asyncio
async def test_p1_4_shutdown_buffers_save_settings_store_mirror(monkeypatch):
    """P1-4: save_settings_store() runs inside buffered_config_write on shutdown and schedules its mirror."""
    monkeypatch.setattr(db_utils, "database", "mongodb://fake")
    monkeypatch.setattr(after_mod.conf, "DATABASE_URL", "mongodb://fake")
    monkeypatch.setattr(db_utils, "_PENDING_MIRRORS", set())
    local_db_utils.mark_store_hydrated("settings")

    mirror_calls: list[tuple[object, str]] = []
    orig_term = after_mod._terminating
    orig_failed = after_mod._shutdown_flush_failed
    after_mod._terminating = False
    after_mod._shutdown_flush_failed = False

    def _fake_save_settings_store():
        # Executed inside asyncio.to_thread; must hit ContextVar buffer rather than needing a running loop.
        db_utils.schedule_mongo_mirror({"theme": "dark"}, "settings")
        return True

    def _capture_schedule(data, db):
        mirror_calls.append((data, db))

    try:
        with (
            patch("bot.workers.handlers.settings.save_settings_store", side_effect=_fake_save_settings_store),
            patch.object(db_utils, "schedule_mongo_mirror", side_effect=_capture_schedule),
            patch.object(db_utils, "save2db_queue_and_batches", AsyncMock(return_value=True)),
            patch.object(db_utils, "save2db2", AsyncMock(return_value=True)),
            patch.object(db_utils, "flush_mongo_mirrors", AsyncMock(return_value=True)),
            patch.object(after_mod, "kill_all_active_encoders", AsyncMock()),
            patch.object(after_mod, "cancel_prefetch"),
            patch.object(after_mod, "cancel_background_tasks", AsyncMock(return_value=0)),
            patch.object(after_mod.tele, "send_message", AsyncMock()),
            patch.object(after_mod.pyro, "stop", AsyncMock()),
            patch.object(after_mod.tele, "disconnect", AsyncMock()),
        ):
            await after_mod.on_termination(exit_process=False)
        assert ({"theme": "dark"}, "settings") in mirror_calls
        assert after_mod._shutdown_flush_failed is False
    finally:
        after_mod._terminating = orig_term
        after_mod._shutdown_flush_failed = orig_failed


@pytest.mark.asyncio
async def test_p1_5_flush_mongo_mirrors_propagates_failures_and_sets_flag(monkeypatch):
    """P1-5: flush_mongo_mirrors() returns False on False result, exception, cancellation, or timeout."""
    monkeypatch.setattr(db_utils, "database", "mongodb://fake")
    monkeypatch.setattr(db_utils, "_PENDING_MIRRORS", set())

    # 1. Task returns False -> False
    with patch.object(db_utils, "_flush_single_mongo_store", return_value=False):
        db_utils._schedule_state_store_mirror_task("workflows", 1)
        assert await db_utils.flush_mongo_mirrors(timeout=1.0) is False

    # 2. Task raises -> False
    with patch.object(db_utils, "save2db2", AsyncMock(side_effect=RuntimeError("boom"))):
        db_utils.schedule_mongo_mirror({"a": 1}, "settings")
        assert await db_utils.flush_mongo_mirrors(timeout=1.0) is False

    # 3. Task cancelled while pending during flush -> False
    gate = asyncio.Event()
    async def _never_returns():
        await gate.wait()
        return True

    t_cancel = asyncio.create_task(_never_returns())
    db_utils._PENDING_MIRRORS.add(t_cancel)
    t_cancel.add_done_callback(db_utils._PENDING_MIRRORS.discard)
    t_cancel.cancel()
    assert await db_utils.flush_mongo_mirrors(timeout=1.0) is False

    # 4. Task times out -> False (clean up afterward)
    t_slow = asyncio.create_task(_never_returns())
    db_utils._PENDING_MIRRORS.add(t_slow)
    t_slow.add_done_callback(db_utils._PENDING_MIRRORS.discard)
    assert await db_utils.flush_mongo_mirrors(timeout=0.05) is False
    t_slow.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t_slow

    # 5. All succeed -> True
    with patch.object(db_utils, "save2db2", AsyncMock(return_value=True)):
        db_utils.schedule_mongo_mirror({"a": 2}, "settings")
        assert await db_utils.flush_mongo_mirrors(timeout=1.0) is True

    # 6. _flush_state sets _shutdown_flush_failed when flush_mongo_mirrors returns False
    orig_term = after_mod._terminating
    orig_failed = after_mod._shutdown_flush_failed
    after_mod._terminating = False
    after_mod._shutdown_flush_failed = False
    try:
        with (
            patch("bot.workers.handlers.settings.save_settings_store", return_value=True),
            patch.object(db_utils, "save2db_queue_and_batches", AsyncMock(return_value=True)),
            patch.object(db_utils, "save2db2", AsyncMock(return_value=True)),
            patch.object(db_utils, "flush_mongo_mirrors", AsyncMock(return_value=False)),
            patch.object(after_mod, "kill_all_active_encoders", AsyncMock()),
            patch.object(after_mod, "cancel_prefetch"),
            patch.object(after_mod, "cancel_background_tasks", AsyncMock(return_value=0)),
            patch.object(after_mod.tele, "send_message", AsyncMock()),
            patch.object(after_mod.pyro, "stop", AsyncMock()),
            patch.object(after_mod.tele, "disconnect", AsyncMock()),
        ):
            await after_mod.on_termination(exit_process=False)
        assert after_mod._shutdown_flush_failed is True
    finally:
        after_mod._terminating = orig_term
        after_mod._shutdown_flush_failed = orig_failed


def test_p1_6_sqlite_rollback_on_mirror_failure_and_skip_when_stale(tmp_path, monkeypatch):
    """P1-6: local_db_utils._commit() and Auth.write() roll back SQLite on mirror failure unless seq is stale."""
    state = State(str(tmp_path / "state.db"), {})
    orig_state = local_db_utils._state
    orig_closed = local_db_utils._sqlite_closed
    local_db_utils._state = state
    local_db_utils._sqlite_closed = False
    monkeypatch.setattr(db_utils, "database", "mongodb://fake")
    monkeypatch.setattr(db_utils, "filterdb", object())

    try:
        # Seed initial state.
        with patch.object(db_utils, "mirror_state_stores", return_value=True):
            assert local_db_utils._commit(workflows=[{"id": "initial"}]) is True
        assert state.read("workflows", []) == [{"id": "initial"}]

        # Mirror returns False with latest seq -> rolls back.
        with patch.object(db_utils, "mirror_state_stores", return_value=False):
            assert local_db_utils._commit(workflows=[{"id": "should-rollback"}]) is False
        assert state.read("workflows", []) == [{"id": "initial"}]

        # Mirror raises with latest seq -> rolls back.
        with patch.object(db_utils, "mirror_state_stores", side_effect=RuntimeError("mirror err")):
            assert local_db_utils._commit(workflows=[{"id": "should-rollback-exc"}]) is False
        assert state.read("workflows", []) == [{"id": "initial"}]

        # Stale seq -> must NOT roll back newer write.
        def _advance_and_fail(stores, **kw):
            db_utils.reserve_mongo_store_seq({"workflows": [{"id": "newer"}]})
            return False

        with patch.object(db_utils, "mirror_state_stores", side_effect=_advance_and_fail):
            assert local_db_utils._commit(workflows=[{"id": "stale"}]) is False
        assert state.read("workflows", []) == [{"id": "stale"}]

        # Separate DB path in Auth.write().
        auth_db = State(str(tmp_path / "auth.db"), {})
        try:
            auth_obj = auth_mod.Auth.__new__(auth_mod.Auth)
            auth_obj.db = auth_db
            with patch.object(db_utils, "mirror_state_stores", return_value=True):
                assert auth_obj.write({"s1": {"user": 1}}) is True
            assert auth_db.read("web_sessions", {}) == {"s1": {"user": 1}}

            with patch.object(db_utils, "mirror_state_stores", return_value=False):
                assert auth_obj.write({"s2": {"user": 2}}) is False
            assert auth_db.read("web_sessions", {}) == {"s1": {"user": 1}}
        finally:
            auth_db.close()
    finally:
        state.close()
        local_db_utils._state = orig_state
        local_db_utils._sqlite_closed = orig_closed


def test_p1_6_rlock_released_before_commit(monkeypatch):
    """P1-6: job_timeline, workflow_engine, and storyboard release _lock before local_db_utils._commit()."""
    def _lock_is_free_from_other_thread(rlock: threading.RLock) -> bool:
        acquired = []

        def _probe():
            ok = rlock.acquire(blocking=False)
            acquired.append(ok)
            if ok:
                rlock.release()

        t = threading.Thread(target=_probe)
        t.start()
        t.join(timeout=2.0)
        return acquired == [True]

    # 1. job_timeline.record_event(..., persist=True) and flush()
    monkeypatch.setattr(job_timeline, "_loaded", True)
    monkeypatch.setattr(job_timeline, "_jobs", {})
    monkeypatch.setattr(job_timeline, "_owned_sizes", {})
    monkeypatch.setattr(job_timeline, "is_enabled", lambda: True)
    jt_states: list[bool] = []
    with patch.object(local_db_utils, "_commit", side_effect=lambda **kw: jt_states.append(_lock_is_free_from_other_thread(job_timeline._lock)) or True):
        job_timeline.record_event("job1", "queued", persist=True)
        job_timeline.flush()
    assert jt_states == [True, True]

    # 2. workflow_engine.save_workflow() and delete_workflow()
    monkeypatch.setattr(workflow_engine, "_loaded", True)
    monkeypatch.setattr(workflow_engine, "_workflows", [])
    wf_states: list[bool] = []
    with patch.object(local_db_utils, "_commit", side_effect=lambda **kw: wf_states.append(_lock_is_free_from_other_thread(workflow_engine._lock)) or True):
        saved = workflow_engine.save_workflow(
            {
                "id": "wf-test-1",
                "name": "wf-test",
                "trigger": "on_enqueue",
                "condition": {"field": "height", "op": ">=", "value": 720},
                "actions": [{"type": "set_priority", "params": {"priority": "high"}}],
            }
        )
        assert workflow_engine.delete_workflow(saved["id"]) is True
    assert wf_states == [True, True]

    # 3. storyboard.set_manual_tags()
    monkeypatch.setattr(storyboard, "_loaded", True)
    monkeypatch.setattr(storyboard, "_manual_tags", {})
    sb_states: list[bool] = []
    with patch.object(local_db_utils, "_commit", side_effect=lambda **kw: sb_states.append(_lock_is_free_from_other_thread(storyboard._lock)) or True):
        storyboard.set_manual_tags("hist1", ["anime"])
    assert sb_states == [True]


# ======================================================================
# Group B: Security, SSRF & Secret Redaction (P0-2, P1-1, P1-2, P1-3)
# ======================================================================


def test_p0_2_backup_preset_validation_and_no_shell_fallback(tmp_path):
    """P0-2: Backup validation/restore reject unsafe dict and bare-string presets, and custom presets forbid shell fallback."""
    bad_cmds = [
        "ffmpeg -i {} -c copy {} ; id",
        "ffmpeg -i {} -c copy {} | cat",
        "ffmpeg -i {} -c copy $(id) {}",
        "ffmpeg -report -i {} -c copy {}",
        "ffmpeg -/vf /etc/passwd -i {} -c copy {}",
    ]
    for cmd in bad_cmds:
        ok, err, _ = backup_utils.validate_backup_payload(
            {"version": 1, "presets": {"presets": {"evil": {"command": cmd}}}}
        )
        assert ok is False, f"Expected dict preset rejected: {cmd}"
        assert "rejected" in err.lower()

        ok_str, err_str, _ = backup_utils.validate_backup_payload(
            {"version": 1, "presets": {"presets": {"evil": cmd}}}
        )
        assert ok_str is False, f"Expected str preset rejected: {cmd}"
        assert "rejected" in err_str.lower()

        with pytest.raises(ValueError):
            backup_utils._restore_presets(
                {"presets": {"evil": {"command": cmd}}, "deleted_builtins": []},
                mode="merge",
                presets_path=str(tmp_path / "presets.json"),
                persist_db=False,
            )
        with pytest.raises(ValueError):
            backup_utils._restore_presets(
                {"presets": {"evil": cmd}, "deleted_builtins": []},
                mode="merge",
                presets_path=str(tmp_path / "presets.json"),
                persist_db=False,
            )

    # Non-string, non-dict, non-null entry rejected.
    ok_type, _, _ = backup_utils.validate_backup_payload(
        {"version": 1, "presets": {"presets": {"bad": 123}}}
    )
    assert ok_type is False

    # _build_ffmpeg_exec refuses shell fallback when allow_shell_fallback=False.
    with pytest.raises(ValueError):
        transcode_prep._build_ffmpeg_exec(
            "ffmpeg -i {} -c copy {} | cat",
            "in.mkv",
            "out.mkv",
            allow_shell_fallback=False,
        )
    with pytest.raises(ValueError):
        transcode_prep._build_ffmpeg_exec(
            'ffmpeg -i "unterminated -c copy {}',
            "in.mkv",
            "out.mkv",
            allow_shell_fallback=False,
        )


def test_p1_1_preset_ffmpeg_template_validator_hardening():
    """P1-1: Reject -/*, stream-specifier filter flags, unsafe filter keys, -vstats, and protocol-bearing metadata."""
    unsafe = [
        ["ffmpeg", "-/vf", "foo.txt", "-i", "{}", "-c", "copy", "{}"],
        ["ffmpeg", "-/filter_complex", "fc.txt", "-i", "{}", "-c", "copy", "{}"],
        ["ffmpeg", "-i", "{}", "-filter:v:0", "movie=/etc/passwd", "{}"],
        ["ffmpeg", "-i", "{}", "-vf:0", "drawtext=fontfile=/tmp/a.ttf:text=hi", "{}"],
        ["ffmpeg", "-i", "{}", "-filter", "scale=1280:-2,lut3d=file=/tmp/x.cube", "{}"],
        ["ffmpeg", "-i", "{}", "-filter:a:0", "atrim=0:1,ashowinfo=log_path=/tmp/l", "{}"],
        ["ffmpeg", "-i", "{}", "-af:0", "asplit,sendcmd=f=/tmp/c", "{}"],
        ["ffmpeg", "-i", "{}", "-vf", "onnx=model_path=/tmp/m.onnx", "{}"],
        ["ffmpeg", "-vstats", "-i", "{}", "-c", "copy", "{}"],
        ["ffmpeg", "-i", "{}", "-metadatafoo=http://evil.test/x", "{}"],
        ["ffmpeg", "-i", "{}", "-metadata", "title=http://evil.test/x", "{}"],
        ["ffmpeg", "-i", "{}", "-metadata:s:a:0", "comment=file:///etc/passwd", "{}"],
        ["ffmpeg", "-i", "{}", "-metadata", "not_key_value", "{}"],
    ]
    for tokens in unsafe:
        reason = preset_utils._check_unsafe_ffmpeg_template_tokens(tokens, len(tokens) - 1)
        assert reason is not None, f"Expected unsafe tokens rejected: {tokens}"

    # Safe metadata and all BUILTIN_PRESETS must remain accepted.
    safe_meta = ["ffmpeg", "-i", "{}", "-metadata", "title=Episode 1", "-c", "copy", "{}"]
    assert preset_utils._check_unsafe_ffmpeg_template_tokens(safe_meta, len(safe_meta) - 1) is None
    for name, info in preset_utils.BUILTIN_PRESETS.items():
        validated = preset_utils.validate_preset_command(info["command"])
        assert validated, f"Builtin preset {name} unexpectedly rejected"


@pytest.mark.asyncio
async def test_p1_2_public_http_strips_headers_and_turbo_ani_bot_block_ssrf(tmp_path, monkeypatch):
    """P1-2: public_http strips sensitive headers cross-origin; turbo/ani_utils/bot_utils block SSRF & redirects."""
    # 1. public_http.request strips sensitive headers on cross-origin redirect.
    seen_headers: list[dict] = []

    class _FakePublicResp:
        def __init__(self, status, headers=None):
            self.status = status
            self.headers = headers or {}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class _FakePublicSession:
        def __init__(self, *args, **kwargs):
            self.calls = 0

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def request(self, method, url, allow_redirects=False, **kw):
            assert allow_redirects is False
            seen_headers.append(dict(kw.get("headers") or {}))
            self.calls += 1
            if self.calls == 1:
                return _FakePublicResp(302, {"Location": "https://other.example/final"})
            return _FakePublicResp(200, {})

    with (
        patch.object(public_http.aiohttp, "ClientSession", _FakePublicSession),
        patch.object(public_http, "resolve_and_validate_public_http_url", AsyncMock(side_effect=lambda u, **kw: u)),
    ):
        async with public_http.request(
            "GET",
            "https://origin.example/start",
            headers={
                "Authorization": "Bearer secret",
                "Cookie": "sid=abc",
                "X-API-Key": "k1",
                "Proxy-Authorization": "Basic xyz",
                "Accept": "application/json",
            },
        ) as resp:
            assert resp.status == 200
    assert seen_headers[0]["Authorization"] == "Bearer secret"
    assert seen_headers[1] == {"Accept": "application/json"}

    # 2. turbo.upload_to_turbo_direct rejects http://, private IP literal, and 302 redirect.
    media = tmp_path / "video.mkv"
    media.write_bytes(b"0" * 64)
    monkeypatch.setattr(turbo_mod.conf, "TURBO_API_KEY", "secret-turbo-key")

    with patch.object(turbo_mod, "get_turbo_upload_server", AsyncMock(return_value="http://up.example.com/upload")):
        res_http = await turbo_mod.upload_to_turbo_direct(str(media))
    assert res_http.success is False and res_http.retryable is False and "HTTPS" in (res_http.error or "")

    with patch.object(turbo_mod, "get_turbo_upload_server", AsyncMock(return_value="https://127.0.0.1/upload")):
        res_ip = await turbo_mod.upload_to_turbo_direct(str(media))
    assert res_ip.success is False and res_ip.retryable is False

    post_kwargs: list[dict] = []

    class _FakeTurboSession:
        def post(self, url, **kw):
            post_kwargs.append(kw)
            return _FakePublicResp(302, {"Location": "https://attacker.example/steal"})

    with (
        patch.object(turbo_mod, "get_turbo_upload_server", AsyncMock(return_value="https://upload.example.com/up")),
        patch("bot.web.intake.resolve_and_validate_public_http_url", AsyncMock(side_effect=lambda u, **kw: u)),
        patch.object(turbo_mod, "get_http_session", AsyncMock(return_value=_FakeTurboSession())),
    ):
        res_redir = await turbo_mod.upload_to_turbo_direct(str(media))
    assert res_redir.success is False and res_redir.retryable is False and res_redir.http_status == 302
    assert post_kwargs and post_kwargs[0]["allow_redirects"] is False

    # Resolve the mocked public origins deterministically. The real URL
    # validator still rejects each redirect destination before any request.
    from urllib.parse import urlsplit

    origins = {"s4.anilist.co", urlsplit(bot_utils.tgp_client.telegraph_api_url).hostname}

    async def origin_dns(host, port, **kwargs):
        assert host in origins
        return [(2, 1, 6, "", ("8.8.8.8", port))]

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", origin_dns)

    # 3. ani_utils.fetch_anilist_hd_poster validates redirect hops with allow_redirects=False.
    ani_calls: list[tuple[str, bool]] = []

    class _FakeAniSession:
        def get(self, url, **kw):
            ani_calls.append((url, kw.get("allow_redirects")))
            return _FakePublicResp(302, {"Location": "http://169.254.169.254/latest/meta-data"})

    with (
        patch.object(ani_utils, "get_ani_info", AsyncMock(return_value={"coverImage": {"large": "https://s4.anilist.co/a.jpg"}})),
        patch.object(ani_utils, "get_http_session", AsyncMock(return_value=_FakeAniSession())),
    ):
        assert await ani_utils.fetch_anilist_hd_poster("Show", category="anime", output_dir=str(tmp_path)) is None
    assert ani_calls == [("https://s4.anilist.co/a.jpg", False)]

    # 4. bot_utils._request_token uses allow_redirects=False and blocks private redirect hops.
    tok_calls: list[tuple[str, bool]] = []

    class _FakeTokSession:
        def get(self, url, **kw):
            tok_calls.append((url, kw.get("allow_redirects")))
            return _FakePublicResp(302, {"Location": "http://127.0.0.1:8080/internal"})

    with (
        patch("bot.utils.http_pool.get_http_session", AsyncMock(return_value=_FakeTokSession())),
        patch("bot.utils.bot_utils.asyncio.sleep", AsyncMock()),
    ):
        assert await bot_utils._request_token() is False
    assert tok_calls and all(ar is False for _, ar in tok_calls)


@pytest.mark.asyncio
async def test_p1_3_secret_redaction_patterns_traceback_and_group_logger(monkeypatch):
    """P1-3: Redacts headers, RBAC keys, signed CDN query params, URIs, exc_info tracebacks, and group_logger."""
    samples = [
        ("Cookie: session=supersecretvalue; theme=dark", "supersecretvalue"),
        ("Set-Cookie: enc_session=abc123def456; HttpOnly", "abc123def456"),
        ("X-API-Key: my_private_api_key_99", "my_private_api_key_99"),
        ("X-Auth-Token: ultra_secret_tok", "ultra_secret_tok"),
        ("Proxy-Authorization: Basic dXNlcjpwYXNz", "dXNlcjpwYXNz"),
        ("key=enc_owner1_abcdef1234567890", "abcdef1234567890"),
        ("https://cdn.example/v.mp4?X-Amz-Signature=deadbeef123&sig=abc999&keyApi=turbok&tgWebAppData=initdata123", "deadbeef123"),
        ("https://cdn.example/v.mp4?sig=abc999&keyApi=turbok&tgWebAppData=initdata123", "abc999"),
        ("https://cdn.example/v.mp4?keyApi=turbok123&tgWebAppData=initdata123", "turbok123"),
        ("https://cdn.example/v.mp4?tgWebAppData=initdata123", "initdata123"),
        ("redis://admin:r3d1sPass@cache.local:6379/0", "r3d1sPass"),
        ("postgres://app:pgSecretPass@db.local:5432/enc", "pgSecretPass"),
        ("socks5://u:socksPass@proxy.local:1080", "socksPass"),
    ]
    for raw, secret in samples:
        scrubbed = log_utils.scrub_log_secrets(raw)
        assert secret not in scrubbed, f"Secret {secret!r} leaked in: {scrubbed!r}"

    # _SecretScrubFilter scrubs formatted exc_info traceback.
    flt = log_utils._SecretScrubFilter()
    try:
        raise RuntimeError("boom postgres://u:tbSecretPass@host/db")
    except RuntimeError:
        import sys

        rec = logging.LogRecord("test", logging.ERROR, __file__, 1, "failed", (), sys.exc_info())
    assert flt.filter(rec) is True
    assert rec.exc_text is not None and "tbSecretPass" not in rec.exc_text
    assert rec.exc_info is None

    # group_logger scrubs trace before tele.send_message.
    monkeypatch.setattr(log_utils.conf, "LOG_CHANNEL", -100999)
    monkeypatch.setattr(log_utils.conf, "LOGS_IN_CHANNEL", True)
    monkeypatch.setattr(log_utils, "_last_group_log_time", 0.0)
    sent_texts: list[str] = []

    async def _fake_exec(fn, chat_id, text, **kw):
        sent_texts.append(text)

    with (
        patch("bot.utils.tg_gate.tg_gate.is_flooded", return_value=False),
        patch("bot.utils.tg_gate.tg_gate.execute", side_effect=_fake_exec),
    ):
        await log_utils.group_logger(e="Crash with X-API-Key: superSecretLogKey and redis://u:pw123@h:6379")
    assert sent_texts
    assert "superSecretLogKey" not in sent_texts[0]
    assert "pw123" not in sent_texts[0]


# ======================================================================
# Group C: Concurrency, ReDoS, Subprocess & Cancellation (P1-8, P1-9, P1-12, P1-13)
# ======================================================================


@pytest.mark.asyncio
async def test_p1_8_clean_all_order_and_pipeline_timeout_preserves_tracking(monkeypatch):
    """P1-8: _execute_clean_all cancels encoders/uploads before clearing DB; timeout preserves tracking state."""
    order: list[str] = []

    async def _kill_enc(**kw):
        order.append("kill_enc")

    async def _cancel_up_ok(**kw):
        order.append("cancel_up")
        return True

    async def _save_ok():
        order.append("save_db")
        return True

    async def _qclean():
        order.append("qclean")

    monkeypatch.setattr(_bot, "queue", {(1, 1): ["ep1", "f", 1]})
    monkeypatch.setattr(_bot, "queue_meta", {(1, 1): {}})
    monkeypatch.setattr(_bot, "batch_queue", {})
    monkeypatch.setattr(_bot, "job_map_overrides", {})
    with (
        patch("bot.workers.encoders.encode.kill_all_active_encoders", side_effect=_kill_enc),
        patch.object(pipeline_mod.upload_pipeline, "cancel_all", side_effect=_cancel_up_ok),
        patch.object(manage_mod, "save2db_queue_and_batches", side_effect=_save_ok),
        patch.object(manage_mod, "qclean", side_effect=_qclean),
        patch.object(manage_mod, "clean_all_aria2", AsyncMock()),
        patch.object(manage_mod, "clean_all_qb", AsyncMock()),
        patch("bot.workers.downloaders.dl_helpers.cancel_prefetch"),
        patch("bot.workers.handlers.queue.sync_active_queue_uids"),
    ):
        msg = await manage_lifecycle._execute_clean_all()
    assert "Workspace Cleaned" in msg
    assert order == ["kill_enc", "cancel_up", "save_db", "qclean"]

    # If cancel_all returns False, queue and workspace are NOT wiped.
    monkeypatch.setattr(_bot, "queue", {(1, 2): ["ep2", "f", 1]})
    save_mock = AsyncMock(return_value=True)
    qclean_mock = AsyncMock()
    with (
        patch("bot.workers.encoders.encode.kill_all_active_encoders", AsyncMock()),
        patch.object(pipeline_mod.upload_pipeline, "cancel_all", AsyncMock(return_value=False)),
        patch.object(manage_mod, "save2db_queue_and_batches", save_mock),
        patch.object(manage_mod, "qclean", qclean_mock),
    ):
        partial_msg = await manage_lifecycle._execute_clean_all()
    assert "Partial Cleanup" in partial_msg
    assert (1, 2) in _bot.queue
    save_mock.assert_not_awaited()
    qclean_mock.assert_not_awaited()

    # UploadPipelineManager.cancel_all() preserves tracking state on worker timeout.
    mgr = pipeline_mod.UploadPipelineManager()
    stop_gate = asyncio.Event()

    async def _stubborn_worker():
        while not stop_gate.is_set():
            try:
                await stop_gate.wait()
            except asyncio.CancelledError:
                continue

    worker_task = asyncio.create_task(_stubborn_worker())
    await asyncio.sleep(0)
    mgr._worker_task = worker_task
    mgr._active_ctx = SimpleNamespace(queue_id=(9, 9), video_cover_override=None, thumb_path=None)
    mgr._in_flight_qids.add((9, 9))
    mgr._queue = asyncio.Queue()

    stopped = await mgr.cancel_all(timeout=0.05)
    assert stopped is False
    assert mgr._active_ctx is not None
    assert (9, 9) in mgr._in_flight_qids
    assert mgr._worker_task is worker_task
    assert mgr._shutting_down is True
    assert mgr._preserve_checkpoints_on_cancel is True

    # Clean up stubborn task cleanly.
    stop_gate.set()
    await worker_task
    mgr.reset()


def test_p1_9_compile_safe_regex_rejects_nullable_overlap_redos():
    """P1-9: compile_safe_regex() rejects nullable/overlapping branch repeats without blocking valid patterns."""
    for pat in (r"(?:a|a?){20}b", r"(?:a?b|ab){20}c", r"(?:a|(?:a)?){20}b"):
        with pytest.raises(ValueError):
            queue_query.compile_safe_regex(pat)

    for safe in (r"(?:foo|bar)+", r"(?:1080|720)p", r"ep(?:isode)?"):
        assert queue_query.compile_safe_regex(safe) is not None, f"Safe pattern unexpectedly rejected: {safe}"


@pytest.mark.asyncio
async def test_p1_12_spawn_worker_reaps_proc_group_on_write_or_cancel(monkeypatch):
    """P1-12: _spawn_worker terminates proc group, closes stdin, and shields wait() on write/drain failure."""
    for exc_factory in (lambda: BrokenPipeError("pipe closed"), lambda: asyncio.CancelledError()):
        terminated: list[object] = []
        closed = False
        waited = False

        class _FakeStdin:
            def write(self, data):
                pass

            async def drain(self):
                raise exc_factory()

            def close(self):
                nonlocal closed
                closed = True

        class _FakeProc:
            pid = 424242
            returncode = None
            stdin = _FakeStdin()

            async def wait(self):
                nonlocal waited
                await asyncio.sleep(0.01)
                self.returncode = -9
                waited = True
                return -9

        fake_proc = _FakeProc()
        monkeypatch.setattr(ytdlp_utils, "_collect_worker_site_paths", lambda folder: [])
        monkeypatch.setattr(ytdlp_utils.asyncio, "create_subprocess_exec", AsyncMock(return_value=fake_proc))
        monkeypatch.setattr(ytdlp_utils, "_terminate_proc_group", lambda p: terminated.append(p))

        expected = asyncio.CancelledError if isinstance(exc_factory(), asyncio.CancelledError) else BrokenPipeError
        with pytest.raises(expected):
            await ytdlp_utils._spawn_worker(".", {"action": "probe"})

        assert terminated == [fake_proc]
        assert closed is True
        assert waited is True


@pytest.mark.asyncio
async def test_p1_13_transcode_cancel_preserves_kept_original_dl(tmp_path):
    """P1-13: transcode.py CancelledError cleanup never deletes ctx.dl when kept_original_path=True or ctx.out==ctx.dl."""
    from pathlib import Path

    src = Path(transcode_mod.__file__).read_text(encoding="utf-8")
    assert "if tmp_p is ctx.out and (" in src
    assert "ctx.kept_original_path" in src
    assert "os.path.abspath(tmp_p) == os.path.abspath(ctx.dl)" in src

    # Execute the exact cleanup loop logic from transcode.py's CancelledError block.
    import textwrap

    start = src.index("            for tmp_p in (ctx.out, ctx.o_out, ctx._out):")
    end = src.index("            if thumb2:", start)
    loop_src = textwrap.dedent(src[start:end])
    snippet = "async def _cleanup(ctx, _valid_ckpt_out, os, asyncio, s_remove):\n" + textwrap.indent(loop_src, "    ")
    ns: dict = {}
    exec(compile(snippet, "transcode_cancel_cleanup", "exec"), ns)
    cleanup_fn = ns["_cleanup"]

    dl = tmp_path / "source.mkv"
    dl.write_bytes(b"source-data")
    o_out = tmp_path / "other.mkv"
    o_out.write_bytes(b"temp-data")
    removed: list[str] = []

    ctx_same = SimpleNamespace(out=str(dl), dl=str(dl), o_out=str(o_out), _out=None, kept_original_path=False)
    await cleanup_fn(ctx_same, None, os, asyncio, lambda p: removed.append(p))
    assert str(dl) not in removed
    assert str(o_out) in removed

    removed.clear()
    other_kept = tmp_path / "kept.mkv"
    ctx_kept = SimpleNamespace(out=str(other_kept), dl=str(tmp_path / "different.mkv"), o_out=None, _out=None, kept_original_path=True)
    await cleanup_fn(ctx_kept, None, os, asyncio, lambda p: removed.append(p))
    assert str(other_kept) not in removed
