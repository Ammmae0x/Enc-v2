"""Focused TDD regression suite covering all 19 Master Forensic Remediation items (CRIT-01 .. LOW-19)."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import re
import sqlite3
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import urlencode

import pytest
from aiohttp.test_utils import TestClient, TestServer

from bot import bot_id
from bot.config import _bot, conf
from bot.utils import (
    adaptive_brain,
    alerts_hub,
    autorule_utils,
    convex_hull,
    db_utils,
    job_timeline,
    local_db_utils,
    media_sampling,
    media_studio_pipeline,
    nsfw_visual,
    preprocess_studio,
    sample_utils,
    sqlite_state,
    storyboard,
    telemetry,
    workflow_engine,
    wrapped_report,
    ytdlp_utils,
    ytdlp_worker,
)
from bot.web import auth as web_auth
from bot.web import media as web_media
from bot.web import rbac, telegram_webapp
from bot.web.server import create_app
from bot.workers.auto import transcode_prep
from bot.workers.downloaders import dl_helpers
from bot.workers.handlers import queue as queue_handler
from bot.workers.handlers import queue_enqueue
from tests.dashboard_client import dashboard_post

SECRET = "forensic-remediation-master-secret"
AUTH = {"Authorization": f"Bearer {SECRET}"}
REPO_ROOT = Path(__file__).resolve().parent.parent


def _sign_init_data(
    bot_token: str,
    fields_override: dict[str, str] | None = None,
    *,
    user: dict | None = None,
    auth_date: int | None = None,
) -> str:
    fields: dict[str, str] = {
        "auth_date": str(int(time.time() if auth_date is None else auth_date)),
        "query_id": "AAHdF6IQAAAAAN0XohDhrOrc",
    }
    if user is not None:
        fields["user"] = json.dumps(user, separators=(",", ":"))
    if fields_override:
        fields.update(fields_override)
    check = "\n".join(f"{k}={fields[k]}" for k in sorted(fields))
    secret_key = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
    fields["hash"] = hmac.new(secret_key, check.encode("utf-8"), hashlib.sha256).hexdigest()
    return urlencode(fields)


# ---------------------------------------------------------------------------
# CRIT-01: SQLite-mode startup deadlock (non-reentrant threading.Lock)
# ---------------------------------------------------------------------------


def test_crit01_sqlite_startup_load_local_db_no_deadlock(tmp_path):
    assert type(local_db_utils._local_db_lock).__name__ == "RLock"
    db_path = tmp_path / "crit01.sqlite3"
    prev_state = local_db_utils._state
    prev_closed = local_db_utils._sqlite_closed
    try:
        local_db_utils._state = None
        local_db_utils._sqlite_closed = False
        local_db_utils.init_local_db(str(db_path))
        # Persist the thumb-deleted sentinel via save2db_lcl2 so _restore_state -> is_local_thumb_deleted runs
        assert local_db_utils.save2db_lcl2("thumb", dict(local_db_utils.DELETED_OVERRIDE_SENTINEL)) is True

        errors: list[BaseException] = []

        def _worker():
            try:
                local_db_utils.load_local_db()
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        t = threading.Thread(target=_worker, daemon=True)
        t.start()
        t.join(timeout=5.0)
        assert not t.is_alive(), "load_local_db() deadlocked on reentrant lock!"
        assert not errors, f"load_local_db() raised: {errors!r}"
        assert local_db_utils.is_local_thumb_deleted() is True
    finally:
        if local_db_utils._state is not None:
            local_db_utils._state.close()
        local_db_utils._state = prev_state
        local_db_utils._sqlite_closed = prev_closed


# ---------------------------------------------------------------------------
# CRIT-02: Persistence collapse (SQLite FKs + MongoDB mirroring for 8 stores)
# ---------------------------------------------------------------------------


def test_crit02_sqlite_roundtrip_all_8_media_os_stores_with_fk_on(tmp_path):
    db_path = tmp_path / "crit02_fk.sqlite3"
    st = sqlite_state.State(str(db_path), {})
    try:
        conn = sqlite3.connect(str(db_path))
        conn.execute("PRAGMA foreign_keys = ON")
        registered = {row[0] for row in conn.execute("SELECT name FROM stores")}
        conn.close()
        for store in sqlite_state.BUILTIN_STORES:
            assert store in registered, f"{store} missing from stores FK registry"

        payloads = {
            "webhooks": {"wh1": {"url": "https://example.com/hook"}},
            "web_sessions": {"sess1": {"exp": 9999999999.0}},
            "api_keys": {"k1": {"id": "k1", "role": "viewer", "token_hash": "abc"}},
            "alerts_hub": {"a1": {"name": "a1", "channel": "telegram", "cooldown_sec": 60}},
            "workflows": [{"id": "wf1", "name": "WF", "enabled": True}],
            "history_manual_tags": {"hist01": ["#fav"]},
            "job_timelines": [{"job_id": "j1", "events": []}],
            "adaptive_calibration": {"libx265|mkv|1080p|anime|medium": {"bias": 1.05, "samples": 2}},
        }
        st.write(**payloads)
    finally:
        st.close()

    reopened = sqlite_state.State(str(db_path), {})
    try:
        for key, expected in payloads.items():
            assert reopened.read(key) == expected
    finally:
        reopened.close()


@pytest.mark.asyncio
async def test_crit02_mongodb_mirroring_and_reload_without_503(tmp_path, monkeypatch):
    from bot.startup.before import load_mongo_media_os_stores

    class FakeCollection:
        def __init__(self):
            self.docs: dict[str, dict] = {}

        def find_one(self, query, projection=None):
            doc = self.docs.get(query.get("_id"))
            if doc is None:
                return None
            if isinstance(projection, dict):
                return {k: doc[k] for k in projection if k in doc}
            return dict(doc)

        def update_one(self, query, update, upsert=False):
            doc_id = query["_id"]
            base = dict(self.docs.get(doc_id) or {"_id": doc_id})
            base.update(update.get("$set") or {})
            self.docs[doc_id] = base

    fake_db = FakeCollection()
    prev_state = local_db_utils._state
    prev_closed = local_db_utils._sqlite_closed
    try:
        local_db_utils._state = None
        local_db_utils._sqlite_closed = False
        monkeypatch.setattr(conf, "DATABASE_URL", "mongodb://fake-host/db", raising=False)
        monkeypatch.setattr(db_utils, "database", "mongodb://fake-host/db", raising=False)
        monkeypatch.setattr(db_utils, "filterdb", fake_db, raising=False)
        monkeypatch.setattr(local_db_utils, "LOCAL_STATE_DB", str(tmp_path / "ephemeral.sqlite3"), raising=False)

        rbac.reset_memory()
        alerts_hub.reset_memory()
        workflow_engine.reset_memory()
        storyboard.reset_memory()
        job_timeline.reset_memory()
        adaptive_brain.reset_memory()

        monkeypatch.setattr(_bot, "job_timeline_enabled", True, raising=False)
        monkeypatch.setattr(_bot, "rbac_enabled", True, raising=False)

        # Write across all 8 stores while local SQLite _state is None (pure Mongo mode)
        created_key = rbac.create_key("mongo-viewer", role="viewer", ttl_days=7)
        await alerts_hub.change(
            "save",
            {"name": "tg-ops", "channel": "telegram", "events": ["oom_storm"], "cooldown_sec": 60},
        )
        workflow_engine.save_workflow(
            {
                "id": "mongo-wf",
                "name": "Mongo WF",
                "trigger": "on_enqueue",
                "condition": {"field": "size_mb", "op": ">=", "value": 10},
                "actions": [{"type": "select_preset", "params": {"preset": "hevc_bal"}}],
            }
        )
        storyboard.set_manual_tags("hist_mongo", ["keepers"])
        job_timeline.record_event("j-mongo", "queued", detail="ok")
        job_timeline.flush()
        d = adaptive_brain.decide(
            name="m.mkv", input_bytes=200_000_000, duration_seconds=600, height=1080, mode="recommend"
        )
        adaptive_brain.record_actual_outcome(d, 100_000_000, persist=True)
        assert local_db_utils._commit(
            webhooks={"wh_m": {"url": "https://example.com"}},
            memory_blackbox={"updated_at": 1.0, "trigger": "test", "samples": [{"pct": 90.0}]},
        ) is True
        auth_state = web_auth.Auth()
        auth_state.sessions["s_mongo"] = {"exp": time.time() + 3600}
        auth_state.write(dict(auth_state.sessions))
        await db_utils.flush_mongo_mirrors(timeout=5.0)

        # Verify all 8 stores landed in MongoDB filterdb document
        mongo_doc = fake_db.docs.get(bot_id) or {}
        for store in sqlite_state.BUILTIN_STORES:
            assert store in mongo_doc, f"{store} was not mirrored to MongoDB filterdb"

        # Simulate full Railway ephemeral-disk restart (fresh SQLite file, wiped memory)
        rbac.reset_memory()
        alerts_hub.reset_memory()
        workflow_engine.reset_memory()
        storyboard.reset_memory()
        job_timeline.reset_memory()
        adaptive_brain.reset_memory()

        local_db_utils.init_local_db(str(tmp_path / "restarted.sqlite3"))
        load_mongo_media_os_stores(fake_db)

        # Verify endpoints work with zero 503 and restore state from MongoDB
        async with TestClient(TestServer(create_app(SECRET))) as client:
            r_keys = await client.get("/api/keys", headers=AUTH)
            assert r_keys.status == 200
            assert any(k["id"] == created_key["id"] for k in (await r_keys.json())["items"])

            await alerts_hub.load()
            r_alerts = await client.get("/api/alerts", headers=AUTH)
            assert r_alerts.status == 200
            assert any(a["name"] == "tg-ops" for a in (await r_alerts.json())["items"])

            r_wfs = await client.get("/api/workflows", headers=AUTH)
            assert r_wfs.status == 200
            assert any(w["id"] == "mongo-wf" for w in (await r_wfs.json())["items"])

            assert "#keepers" in storyboard.tags_for_record("hist_mongo", {})
            assert job_timeline.get_timeline("j-mongo") is not None
            assert adaptive_brain.calibration_snapshot()["total_samples"] >= 1
    finally:
        rbac.reset_memory()
        alerts_hub.reset_memory()
        workflow_engine.reset_memory()
        storyboard.reset_memory()
        job_timeline.reset_memory()
        adaptive_brain.reset_memory()
        if local_db_utils._state is not None:
            local_db_utils._state.close()
        local_db_utils._state = prev_state
        local_db_utils._sqlite_closed = prev_closed


# ---------------------------------------------------------------------------
# CRIT-03: All 8+ Media OS feature flags read _bot runtime state (not just conf)
# ---------------------------------------------------------------------------


def test_crit03_media_os_flags_read_runtime_bot_state(monkeypatch):
    for k, default in (
        ("adaptive_per_title_mode", "off"),
        ("studio_denoise_preset", "off"),
        ("studio_hdr_tonemap_mode", "off"),
        ("studio_loudness_profile", "passthrough"),
        ("studio_auto_chapters", False),
        ("studio_dialogue_boost_downmix", False),
        ("studio_track_hygiene", False),
        ("storyboard_enabled", False),
        ("workflow_engine_enabled", False),
        ("job_timeline_enabled", False),
        ("alerts_hub_enabled", False),
        ("wrapped_report_enabled", False),
        ("rbac_enabled", False),
        ("telegram_webapp_enabled", False),
    ):
        monkeypatch.setattr(conf, k, default, raising=False)
        monkeypatch.setattr(_bot, k, default, raising=False)

    assert adaptive_brain.is_enabled() is False
    assert convex_hull.is_enabled() is False
    assert preprocess_studio.is_enabled() is False
    assert storyboard.is_enabled() is False
    assert workflow_engine.is_enabled() is False
    assert job_timeline.is_enabled() is False
    assert alerts_hub.is_enabled() is False
    assert wrapped_report.is_enabled() is False
    assert rbac.is_enabled() is False
    assert telegram_webapp.is_enabled() is False

    # Toggle ONLY on _bot at runtime -> all helpers must immediately return True / active mode
    monkeypatch.setattr(_bot, "adaptive_per_title_mode", "auto", raising=False)
    monkeypatch.setattr(_bot, "studio_denoise_preset", "light", raising=False)
    monkeypatch.setattr(_bot, "storyboard_enabled", True, raising=False)
    monkeypatch.setattr(_bot, "workflow_engine_enabled", True, raising=False)
    monkeypatch.setattr(_bot, "job_timeline_enabled", True, raising=False)
    monkeypatch.setattr(_bot, "alerts_hub_enabled", True, raising=False)
    monkeypatch.setattr(_bot, "wrapped_report_enabled", True, raising=False)
    monkeypatch.setattr(_bot, "rbac_enabled", True, raising=False)
    monkeypatch.setattr(_bot, "telegram_webapp_enabled", True, raising=False)

    assert adaptive_brain.get_mode() == "auto"
    assert adaptive_brain.is_enabled() is True
    assert convex_hull.is_enabled() is True
    assert preprocess_studio.is_enabled() is True
    assert storyboard.is_enabled() is True
    assert workflow_engine.is_enabled() is True
    assert job_timeline.is_enabled() is True
    assert alerts_hub.is_enabled() is True
    assert wrapped_report.is_enabled() is True
    assert rbac.is_enabled() is True
    assert telegram_webapp.is_enabled() is True


# ---------------------------------------------------------------------------
# CRIT-04: yt-dlp worker DASH download does not abort on .no-ffmpeg
# ---------------------------------------------------------------------------


def test_crit04_ytdlp_worker_dash_deferred_merger_no_broken_ffmpeg(tmp_path):
    import importlib

    yt_dlp = pytest.importorskip("yt_dlp")
    opts = ytdlp_worker._base_ydl_opts({"allow_private": True})
    assert "ffmpeg_location" not in opts

    deferred_cls = ytdlp_worker._install_parent_deferred_merger()
    ydl_mod = importlib.import_module("yt_dlp.YoutubeDL")
    ffmpeg_pp_mod = importlib.import_module("yt_dlp.postprocessor.ffmpeg")
    assert ydl_mod.FFmpegMergerPP is deferred_cls
    assert ffmpeg_pp_mod.FFmpegMergerPP is deferred_cls

    v_file = tmp_path / "clip.f137.mp4"
    a_file = tmp_path / "clip.f140.m4a"
    v_file.write_bytes(b"video-bytes")
    a_file.write_bytes(b"audio-bytes")

    # Verify FFmpegMergerPP works for bestvideo*+bestaudio/best without spawning subprocesses
    with (
        patch("subprocess.Popen", side_effect=AssertionError("subprocess forbidden")),
        yt_dlp.YoutubeDL(
            {
                "quiet": True,
                "no_warnings": True,
                "format": "bestvideo*+bestaudio/best",
                "outtmpl": str(tmp_path / "%(id)s.%(ext)s"),
            }
        ) as ydl,
    ):
        ydl.deferred_merge_files = []
        pp = ydl_mod.FFmpegMergerPP(ydl)
        assert pp.available is True
        assert pp.can_merge() is True
        info = {
            "id": "dash1",
            "ext": "mp4",
            "filepath": str(tmp_path / "dash1.mp4"),
            "__files_to_merge": [str(v_file), str(a_file)],
            "requested_formats": [
                {"filepath": str(v_file), "vcodec": "avc1", "acodec": "none"},
                {"filepath": str(a_file), "vcodec": "none", "acodec": "mp4a"},
            ],
        }
        files_to_delete, _returned = pp.run(info)
        assert files_to_delete == []
        assert [p for p, _ in ydl.deferred_merge_files] == [str(v_file), str(a_file)]
        assert v_file.exists() and a_file.exists()


# ---------------------------------------------------------------------------
# CRIT-05: Fail-closed RBAC, operator enqueue scope, and SSE Bearer auth
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_crit05_rbac_fail_closed_operator_enqueue_and_sse_bearer(monkeypatch):
    rbac.reset_memory()
    monkeypatch.setattr(_bot, "rbac_enabled", True, raising=False)
    assert rbac.required_permission("GET", "/api/unknown_secret_endpoint") == "__deny__"
    assert rbac.role_allows("viewer", "__deny__") is False
    assert rbac.role_allows("operator", "enqueue") is True

    with patch("bot.utils.local_db_utils._commit", return_value=True):
        viewer = rbac.create_key("v1", role="viewer", ttl_days=7)
        operator = rbac.create_key("op1", role="operator", ttl_days=7)

        async with TestClient(TestServer(create_app(SECRET))) as client:
            v_hdr = {"Authorization": f"Bearer {viewer['token']}"}
            op_hdr = {"Authorization": f"Bearer {operator['token']}"}

            # Viewer denied on all admin endpoints and unknown routes
            for path in (
                "/api/auth/sessions",
                "/api/backup/download",
                "/api/ops",
                "/api/settings",
                "/api/webhooks",
                "/api/alerts",
                "/api/keys",
                "/api/does_not_exist_probe",
            ):
                resp = await client.get(path, headers=v_hdr)
                assert resp.status == 403, f"viewer unexpectedly got {resp.status} on {path}"

            # Operator allowed to call /api/queue/enqueue (fails input validation 400, NOT 403)
            enq = await dashboard_post(client,
                "/api/queue/enqueue",
                headers={**op_hdr, "Content-Type": "application/json"},
                json={},
            )
            assert enq.status != 403
            # Operator still denied on admin endpoints
            for path in ("/api/settings", "/api/keys", "/api/alerts", "/api/auth/sessions"):
                assert (await client.get(path, headers=op_hdr)).status == 403

            # SSE accepts valid RBAC Bearer key and rejects revoked/invalid keys
            sse_ok = await client.get("/api/stream?once=1", headers=v_hdr)
            assert sse_ok.status == 200
            assert "text/event-stream" in sse_ok.headers.get("Content-Type", "")

            sse_bad = await client.get(
                "/api/stream?once=1", headers={"Authorization": "Bearer enc_invalid_key"}
            )
            assert sse_bad.status == 401

            assert rbac.revoke_key(viewer["id"]) is True
            sse_revoked = await client.get("/api/stream?once=1", headers=v_hdr)
            assert sse_revoked.status == 401
    rbac.reset_memory()


# ---------------------------------------------------------------------------
# HIGH-06: alerts_hub.load() non-clobbering, pipeline hooks, UI wiring
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_high06_alerts_hub_load_preserves_existing_rules(tmp_path):
    db_path = tmp_path / "high06_alerts.sqlite3"
    prev_state = local_db_utils._state
    prev_closed = local_db_utils._sqlite_closed
    try:
        local_db_utils._state = None
        local_db_utils._sqlite_closed = False
        local_db_utils.init_local_db(str(db_path))
        alerts_hub.reset_memory()

        await alerts_hub.change(
            "save",
            {"name": "existing", "channel": "telegram", "events": ["oom_storm"], "cooldown_sec": 60},
        )
        # Simulate restart where in-memory _rules is empty
        alerts_hub.reset_memory(clear_loaded=True)
        await alerts_hub.load()
        await alerts_hub.change(
            "save",
            {"name": "second", "channel": "telegram", "events": ["disk_pressure"], "cooldown_sec": 60},
        )
        names = {row["name"] for row in alerts_hub.snapshot()["items"]}
        assert names == {"existing", "second"}
    finally:
        alerts_hub.reset_memory()
        if local_db_utils._state is not None:
            local_db_utils._state.close()
        local_db_utils._state = prev_state
        local_db_utils._sqlite_closed = prev_closed


@pytest.mark.asyncio
async def test_high06_pipeline_hooks_opt_in_and_ui_wired(monkeypatch):
    workflow_engine.reset_memory()
    monkeypatch.setattr(_bot, "workflow_engine_enabled", False, raising=False)
    monkeypatch.setattr(conf, "workflow_engine_enabled", False, raising=False)
    qmeta_off: dict = {}
    assert (
        transcode_prep.evaluate_media_os_workflows(
            "q1",
            name="ep01.mkv",
            src_meta={"height": 1080},
            input_duration=600.0,
            qmeta_dict=qmeta_off,
            decisions={},
        )
        == {}
    )

    monkeypatch.setattr(_bot, "workflow_engine_enabled", True, raising=False)
    with patch("bot.utils.local_db_utils._commit", return_value=True):
        workflow_engine.save_workflow(
            {
                "id": "wf-hook",
                "name": "Hook Test",
                "trigger": "on_probe",
                "condition": {"field": "height", "op": ">=", "value": 1080},
                "actions": [{"type": "select_preset", "params": {"preset": "hevc_bal"}}],
            }
        )
    qmeta_on: dict = {}
    applied = transcode_prep.evaluate_media_os_workflows(
        "q1",
        name="ep01.mkv",
        src_meta={"height": 1080},
        input_duration=600.0,
        qmeta_dict=qmeta_on,
        decisions={},
    )
    assert applied.get("preset") == "hevc_bal" and qmeta_on.get("preset") == "hevc_bal"
    workflow_engine.reset_memory()

    # Verify UI store exposes all 16 Media OS settings keys and views mount panels
    store_js = (REPO_ROOT / "bot/web/js/store.js").read_text(encoding="utf-8")
    for key in (
        "job_timeline_enabled",
        "alerts_hub_enabled",
        "telegram_webapp_enabled",
        "adaptive_per_title_mode",
        "adaptive_min_ssim_floor",
        "adaptive_probe_slices",
        "studio_hdr_tonemap_mode",
        "studio_denoise_preset",
        "studio_loudness_profile",
        "studio_auto_chapters",
        "studio_dialogue_boost_downmix",
        "studio_track_hygiene",
        "workflow_engine_enabled",
        "rbac_enabled",
        "storyboard_enabled",
        "wrapped_report_enabled",
    ):
        assert key in store_js, f"{key} missing from bot/web/js/store.js"

    settings_js = (REPO_ROOT / "bot/web/js/views/settings.js").read_text(encoding="utf-8")
    workflows_js = (REPO_ROOT / "bot/web/js/views/workflows.js").read_text(encoding="utf-8")
    history_js = (REPO_ROOT / "bot/web/js/views/history.js").read_text(encoding="utf-8")
    assert "alertsHubPanel" in settings_js and "apiKeysPanel" in settings_js
    assert "openPresetComposer" in workflows_js and "openWorkflowSimulator" in workflows_js
    assert "openTimelineModal" in history_js and "attachStoryboardHover" in history_js


# ---------------------------------------------------------------------------
# HIGH-07: OverlayFS file.st_dev != dir.st_dev in reusable_ready_bytes()
# ---------------------------------------------------------------------------


def test_high07_overlayfs_same_mount_vs_cross_device(tmp_path, monkeypatch):
    dl_dir = tmp_path / "dl"
    dl_dir.mkdir()
    target_dl = str(dl_dir / "ep01.mkv")
    ready = dl_helpers.PrefetchManager.ready_path(str(dl_dir), "qid1")
    Path(ready).parent.mkdir(parents=True, exist_ok=True)
    Path(ready).write_bytes(b"0123456789abcdef")

    mgr = dl_helpers.PrefetchManager()
    mgr.ready["qid1"] = {
        "ready_path": ready,
        "dl_path": target_dl,
        "size_bytes": 16,
    }

    real_stat = os.stat
    real_open = os.open
    real_fstat = os.fstat

    # Simulate OverlayFS: dir.st_dev=23, file.st_dev=24, O_TMPFILE in dl_dir has fstat.st_dev=24
    def fake_stat(p, *a, **kw):
        st = real_stat(p, *a, **kw)
        fake_dev = 24 if str(p) == ready else 23
        return os.stat_result(
            (st.st_mode, st.st_ino, fake_dev, st.st_nlink, st.st_uid, st.st_gid, st.st_size, st.st_atime, st.st_mtime, st.st_ctime)
        )

    def fake_fstat(fd):
        st = real_fstat(fd)
        return os.stat_result(
            (st.st_mode, st.st_ino, 24, st.st_nlink, st.st_uid, st.st_gid, st.st_size, st.st_atime, st.st_mtime, st.st_ctime)
        )

    monkeypatch.setattr(os, "stat", fake_stat)
    monkeypatch.setattr(os, "fstat", fake_fstat)
    monkeypatch.setattr(os, "open", real_open)
    assert mgr.reusable_ready_bytes("qid1", target_dl, expected_size=16) == 16

    # Genuine cross-device (file.st_dev=99 != O_TMPFILE fstat.st_dev=24) -> 0
    def fake_stat_exdev(p, *a, **kw):
        st = real_stat(p, *a, **kw)
        fake_dev = 99 if str(p) == ready else 23
        return os.stat_result(
            (st.st_mode, st.st_ino, fake_dev, st.st_nlink, st.st_uid, st.st_gid, st.st_size, st.st_atime, st.st_mtime, st.st_ctime)
        )

    monkeypatch.setattr(os, "stat", fake_stat_exdev)
    assert mgr.reusable_ready_bytes("qid1", target_dl, expected_size=16) == 0


# ---------------------------------------------------------------------------
# HIGH-08: Telegram Mini App auth, missing user ValueError, 300s TTL, CSP
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_high08_telegram_webapp_auth_ttl_missing_user_and_csp(monkeypatch):
    token = "123456:TEST-BOT-TOKEN"
    assert telegram_webapp.DEFAULT_MAX_AUTH_AGE == 300

    # Missing user raises ValueError (NOT TypeError)
    no_user = _sign_init_data(token, user=None)
    with pytest.raises(ValueError):
        telegram_webapp.verify_init_data(no_user, token, owner_raw="777")

    # > 300s replay window rejected by default
    stale = _sign_init_data(token, user={"id": 777}, auth_date=int(time.time()) - 360)
    with pytest.raises(ValueError):
        telegram_webapp.verify_init_data(stale, token, owner_raw="777")

    # Fresh HMAC accepted
    fresh = _sign_init_data(token, user={"id": 777})
    assert telegram_webapp.verify_init_data(fresh, token, owner_raw="777")["user_id"] == 777

    monkeypatch.setattr(conf, "BOT_TOKEN", token, raising=False)
    monkeypatch.setattr(conf, "OWNER", "777", raising=False)
    monkeypatch.setattr(_bot, "telegram_webapp_enabled", False, raising=False)
    monkeypatch.setattr(conf, "telegram_webapp_enabled", False, raising=False)

    async with TestClient(TestServer(create_app(SECRET))) as client:
        r_off = await client.get("/login")
        assert "frame-ancestors 'none'" in r_off.headers["Content-Security-Policy"]

        monkeypatch.setattr(_bot, "telegram_webapp_enabled", True, raising=False)
        r_on = await client.get("/login")
        csp = r_on.headers["Content-Security-Policy"]
        assert "frame-ancestors 'self' https://web.telegram.org https://*.telegram.org" in csp

        # Missing user returns clean HTTP 401 (never unhandled 500)
        r_401 = await dashboard_post(client,
            "/api/auth/telegram",
            json={"init_data": no_user},
            headers={"X-Enc-Dashboard": "1"},
        )
        assert r_401.status == 401

    login_js = (REPO_ROOT / "bot/web/login.js").read_text(encoding="utf-8")
    assert "Telegram" in login_js and "/api/auth/telegram" in login_js


# ---------------------------------------------------------------------------
# HIGH-09: yt-dlp subprocess stability (>64KiB line, >100KiB stderr, shielded cleanup)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_high09_ytdlp_large_json_line_stderr_drain_and_shielded_cleanup(tmp_path):
    # 1. > 64 KiB JSON line parsed cleanly without StreamReader LimitOverrunError
    reader = asyncio.StreamReader(limit=ytdlp_utils._WORKER_LINE_LIMIT)
    big_payload = json.dumps({"ok": True, "blob": "x" * 100_000}).encode("utf-8") + b"\n"
    reader.feed_data(big_payload)
    reader.feed_eof()
    line = await ytdlp_utils._readline_bounded(reader)
    assert len(line) > 90_000
    assert json.loads(line)["ok"] is True

    # 2. > 100 KiB stderr during FFmpeg merge does not deadlock
    script = tmp_path / "fake_ffmpeg.py"
    script.write_text(
        "import sys, pathlib\n"
        "sys.stderr.write('E' * 150000 + '\\n')\n"
        "sys.stderr.flush()\n"
        "pathlib.Path(sys.argv[-1]).write_bytes(b'merged')\n",
        encoding="utf-8",
    )
    in1 = tmp_path / "v.mp4"
    in2 = tmp_path / "a.m4a"
    in1.write_bytes(b"v")
    in2.write_bytes(b"a")

    real_exec = asyncio.create_subprocess_exec

    async def _fake_ffmpeg_exec(*args, **kwargs):
        return await real_exec(sys.executable, str(script), str(args[-1]), **kwargs)

    with patch("asyncio.create_subprocess_exec", side_effect=_fake_ffmpeg_exec):
        merged = await asyncio.wait_for(
            ytdlp_utils._merge_streams(
                [
                    {"path": "v.mp4", "vcodec": "avc1", "acodec": "none"},
                    {"path": "a.m4a", "vcodec": "none", "acodec": "mp4a"},
                ],
                tmp_path,
                reserve=0,
            ),
            timeout=5.0,
        )
    assert merged.read_bytes() == b"merged"

    # 3. Shielded cleanup reaps subprocess even under task cancellation
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "import time; time.sleep(30)",
        start_new_session=True,
    )
    from bot.utils.file_io import temporary_directory

    async with temporary_directory(dir=tmp_path) as work_dir:
        cleanup = asyncio.create_task(ytdlp_utils._shielded_cleanup_worker(proc, None))
        await asyncio.sleep(0)
        cleanup.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cleanup
        assert proc.returncode is not None
        assert Path(work_dir).is_dir()
    assert not Path(work_dir).exists()


# ---------------------------------------------------------------------------
# HIGH-10: workflow_engine.import_legacy_autorules() nested matchers/actions
# ---------------------------------------------------------------------------


def test_high10_import_legacy_autorules_nested_schema():
    raw_rule = autorule_utils.parse_autorule_spec(
        "size>500M height>=1080 vcodec:hevc hdr:true -> preset=av1_fast pri=2"
    )
    imported = workflow_engine.import_legacy_autorules([raw_rule])
    assert len(imported) == 1
    wf = imported[0]
    assert wf["trigger"] == "on_probe"

    match_item = {
        "id": "m1",
        "name": "Movie.4K.HDR.mkv",
        "size_mb": 900,
        "height": 2160,
        "codec": "hevc",
        "hdr": True,
    }
    miss_item = {
        "id": "m2",
        "name": "Clip.720p.mkv",
        "size_mb": 100,
        "height": 720,
        "codec": "h264",
        "hdr": False,
    }
    sim = workflow_engine.dry_run(imported, [match_item, miss_item], trigger="on_probe")
    assert sim["matched_count"] == 1
    assert sim["matches"][0]["id"] == "m1"
    action_types = {a["type"] for a in sim["matches"][0]["planned_actions"]}
    assert "select_preset" in action_types and "set_priority" in action_types


# ---------------------------------------------------------------------------
# HIGH-11: detect_ffmpeg_filters() never caches transient failures
# ---------------------------------------------------------------------------


def test_high11_detect_ffmpeg_filters_does_not_cache_transient_failure():
    preprocess_studio.clear_ffmpeg_filter_cache()
    try:
        fail_proc = SimpleNamespace(returncode=1, stdout="")
        ok_proc = SimpleNamespace(
            returncode=0,
            stdout=" T.. bwdif             V->V       Deinterlace\n ... tonemap           V->V       Tonemap\n",
        )
        with patch("subprocess.run", side_effect=[fail_proc, ok_proc]) as mock_run:
            first = preprocess_studio.detect_ffmpeg_filters()
            assert first == frozenset()
            second = preprocess_studio.detect_ffmpeg_filters()
            assert "bwdif" in second and "tonemap" in second
            # Third call uses cache (no extra subprocess.run)
            third = preprocess_studio.detect_ffmpeg_filters()
            assert third == second
            assert mock_run.call_count == 2
    finally:
        preprocess_studio.clear_ffmpeg_filter_cache()


# ---------------------------------------------------------------------------
# HIGH-12: Stream-copy progress without frame= on FFmpeg 6.1.1
# ---------------------------------------------------------------------------


def test_high12_stream_copy_progress_accepts_out_time_without_frame():
    assert sample_utils._progress_has_stream_copy_output(
        "out_time_us=2500000\ntotal_size=524288\nprogress=end\n"
    ) is True
    assert sample_utils._progress_has_stream_copy_output(
        "out_time_ms=1500000\nprogress=continue\n"
    ) is True
    assert sample_utils._progress_has_stream_copy_output(
        "out_time_us=0\ntotal_size=0\nprogress=end\n"
    ) is False


# ---------------------------------------------------------------------------
# HIGH-13: Supply-chain, container & CI hardening
# ---------------------------------------------------------------------------


def test_high13_supply_chain_dockerfile_workflows_and_requirements():
    dockerfile_lines = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8").splitlines()
    active_df = "\n".join(ln for ln in dockerfile_lines if not ln.lstrip().startswith("#"))
    assert "master-latest" not in active_df
    assert re.search(r"^USER\s+\S+", active_df, re.MULTILINE)

    ci_yml = (REPO_ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    assert "find bot/web -name '*.js'" in ci_yml
    for m in re.finditer(r"uses:\s*([^\s#]+)", ci_yml):
        assert re.search(r"@[0-9a-f]{40}$", m.group(1)), f"Unpinned action in ci.yml: {m.group(1)}"

    rel_yml = (REPO_ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
    assert "permissions: {}" in rel_yml
    for m in re.finditer(r"uses:\s*([^\s#]+)", rel_yml):
        assert re.search(r"@[0-9a-f]{40}$", m.group(1)), f"Unpinned action in release.yml: {m.group(1)}"

    reqs = [
        ln.strip()
        for ln in (REPO_ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines()
        if ln.strip() and not ln.strip().startswith("#")
    ]
    for req in reqs:
        assert any(op in req for op in ("==", ">=", "~=")), f"Unpinned requirement: {req}"


# ---------------------------------------------------------------------------
# MED-14: FFmpeg filtergraph injection in scale_filter
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_med14_scale_filter_injection_rejected():
    assert preprocess_studio.validate_scale_filter("keep") is None
    assert preprocess_studio.validate_scale_filter("-2:1080") == "scale=-2:1080"
    assert (
        preprocess_studio.validate_scale_filter("scale=1280:720:flags=lanczos")
        == "scale=1280:720:flags=lanczos"
    )
    assert (
        preprocess_studio.validate_scale_filter("w=1920:h=-2:force_original_aspect_ratio=decrease")
        == "scale=1920:-2:force_original_aspect_ratio=decrease"
    )

    hostile_inputs = [
        "-2:1080,movie=/etc/passwd",
        "1280:720;sendcmd=0",
        "1280:720:flags=lanczos,drawtext=text='pwn'",
        "[0:v]scale=1280:720",
        "-2:-2",
        "1280:720:eval=frame",
        "1280:720\nmovie=/etc/shadow",
    ]
    for payload in hostile_inputs:
        with pytest.raises(ValueError):
            preprocess_studio.validate_scale_filter(payload)

    async with TestClient(TestServer(create_app(SECRET))) as client:
        res = await dashboard_post(client,
            "/api/studio/plan",
            headers={**AUTH, "Content-Type": "application/json"},
            json={"scale_filter": "-2:1080,movie=/etc/passwd"},
        )
        assert res.status == 400


# ---------------------------------------------------------------------------
# MED-15: workflows/dry_run schema & cooldown_sec bounds
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_med15_workflows_dry_run_and_alerts_cooldown_bounds():
    async with TestClient(TestServer(create_app(SECRET))) as client:
        # Deeply nested / invalid dry_run payloads rejected with 400
        deep = {"a": {"b": {"c": {"d": {"e": 1}}}}}
        r1 = await dashboard_post(client,
            "/api/workflows/dry_run",
            headers={**AUTH, "Content-Type": "application/json"},
            json={"items": [deep]},
        )
        assert r1.status == 400

        r2 = await dashboard_post(client,
            "/api/workflows/dry_run",
            headers={**AUTH, "Content-Type": "application/json"},
            json={"rules": [{"id": "bad rule with spaces", "condition": {}, "actions": []}]},
        )
        assert r2.status == 400

        # Invalid cooldown_sec rejected with 400; 0 and 86400 accepted
        with patch("bot.utils.local_db_utils._commit", return_value=True):
            alerts_hub.reset_memory()
            for bad_cd in (-1, 86401, True, "abc", 12.5):
                r_bad = await dashboard_post(client,
                    "/api/alerts/save",
                    headers={**AUTH, "Content-Type": "application/json"},
                    json={
                        "name": "cd-test",
                        "channel": "telegram",
                        "events": ["oom_storm"],
                        "cooldown_sec": bad_cd,
                    },
                )
                assert r_bad.status == 400, f"Expected 400 for cooldown_sec={bad_cd!r}"

            for good_cd in (0, 86400):
                r_ok = await dashboard_post(client,
                    "/api/alerts/save",
                    headers={**AUTH, "Content-Type": "application/json"},
                    json={
                        "name": f"cd-ok-{good_cd}",
                        "channel": "telegram",
                        "events": ["oom_storm"],
                        "cooldown_sec": good_cd,
                    },
                )
                assert r_ok.status == 200
            alerts_hub.reset_memory()


# ---------------------------------------------------------------------------
# MED-16: Global json_body rejects NaN/Infinity + ytc_ callback fallthrough
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_med16_json_body_rejects_non_finite_and_ytc_rejects_unknown_action(monkeypatch):
    async with TestClient(TestServer(create_app(SECRET))) as client:
        for raw in ('{"cooldown_sec": NaN}', '{"x": Infinity}', '{"x": -Infinity}'):
            res = await dashboard_post(client,
                "/api/alerts/save",
                headers={**AUTH, "Content-Type": "application/json"},
                data=raw.encode("utf-8"),
            )
            assert res.status == 400

    # ytc_ unknown action must NOT consume token or enqueue
    tok = "tok12345"
    queue_handler._YT_COLLECTION_TOKENS[tok] = {
        "ts": time.time(),
        "sender_id": 42,
        "chat_id": 42,
        "base_msg_id": 1,
        "items": [{"url": "https://example.com/v1"}],
        "options": {},
    }
    answer_mock = AsyncMock()
    enqueue_mock = AsyncMock()
    monkeypatch.setattr(queue_handler, "user_is_allowed", lambda uid: True)
    monkeypatch.setattr(queue_handler, "extract_callback_identity", lambda q: (42, 42, 1, f"ytc_bogus_{tok}"))
    monkeypatch.setattr(queue_handler, "safe_callback_answer", answer_mock)
    monkeypatch.setattr(queue_enqueue, "_enqueue_yt_collection_items", enqueue_mock)
    try:
        await queue_enqueue.yt_collection_callback(None, object())
        answer_mock.assert_awaited_once()
        _, kwargs = answer_mock.call_args
        assert kwargs.get("show_alert") is True
        enqueue_mock.assert_not_awaited()
        assert tok in queue_handler._YT_COLLECTION_TOKENS
    finally:
        queue_handler._YT_COLLECTION_TOKENS.pop(tok, None)


# ---------------------------------------------------------------------------
# MED-17: Storyboard LRU cache pollution & tag_summary() history_id
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_med17_storyboard_cache_pollution_and_tag_summary_history_id(monkeypatch):
    storyboard.reset_memory()
    assert storyboard.cache_strip("bad1", b"not-a-jpeg") is False
    assert storyboard.get_cached_strip("bad1") is None

    real_jpeg = storyboard.generate_placeholder_strip("real-entry")
    assert storyboard.cache_strip("real0001", real_jpeg) is True

    monkeypatch.setattr(_bot, "storyboard_enabled", True, raising=False)
    monkeypatch.setattr(
        "bot.utils.history_utils.history_records_snapshot",
        lambda: [],
    )
    async with TestClient(TestServer(create_app(SECRET))) as client:
        for i in range(storyboard.MAX_CACHE_ITEMS + 5):
            r = await client.get(f"/api/history/storyboard/deadbeef{i:04d}", headers=AUTH)
            assert r.status == 200
    # Real cached entry was NOT evicted by unknown ID lookups
    assert storyboard.get_cached_strip("real0001") == real_jpeg

    # tag_summary() computes media.history_id(rec) when raw records omit history_id
    raw_rec = {
        "name": "ep01.mkv",
        "output_chat": -1001234567890,
        "output_msg": 42,
        "timestamp": 1_700_000_000,
        "input_bytes": 200_000_000,
        "output_bytes": 100_000_000,
    }
    computed_hid = web_media.history_id(raw_rec)
    assert computed_hid
    with patch("bot.utils.local_db_utils._commit", return_value=True):
        storyboard.set_manual_tags(computed_hid, ["pick"])
    counts = storyboard.tag_summary([raw_rec])
    assert counts.get("#pick") == 1
    storyboard.reset_memory()


# ---------------------------------------------------------------------------
# MED-18: OOM guard available_bytes + media_studio_pipeline audio/sub conflicts
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_med18_oom_guard_available_bytes_and_studio_audio_sub_safety(monkeypatch):
    mem = telemetry.read_container_memory()
    assert "available_bytes" in mem and "available_mb" in mem

    # adaptive_brain.probe_complexity respects available_bytes even if available_mb absent
    monkeypatch.setattr(
        telemetry,
        "read_container_memory",
        lambda **kw: {"available_bytes": 32 * 1024 * 1024, "free_bytes": 512 * 1024 * 1024},
    )
    res = await adaptive_brain.probe_complexity(
        "in.mkv", ["ffmpeg"], "out.mkv", 120.0, 1_000_000.0, min_free_ram_mb=128
    )
    assert res["probed"] is False and res["reason"] == "low_ram"

    # media_sampling prefers available_bytes over free_bytes
    monkeypatch.setattr(
        media_sampling,
        "read_container_memory",
        lambda: {"available_bytes": 16 * 1024**2, "free_bytes": 512 * 1024**2},
    )
    with pytest.raises(RuntimeError, match="Insufficient headroom"):
        await media_sampling.run("-version")

    # nsfw_visual prefers available_bytes over free_bytes
    monkeypatch.setattr(
        nsfw_visual,
        "read_container_memory",
        lambda **kw: {"source": "cgroup_v2", "available_bytes": 16 * 1024**2, "free_bytes": 512 * 1024**2},
    )
    assert nsfw_visual._headroom(128) is False

    # Stereo/mono inputs skip dialogue_boost_downmix cleanly (no channel drop)
    stereo_plan = media_studio_pipeline.build_studio_plan(
        dialogue_boost_downmix=True,
        audio_streams=[{"channels": 2, "tags": {"language": "eng"}}],
        hygiene_tags=False,
    )
    assert not any("pan=stereo" in f for f in stereo_plan.audio_filters)
    assert any("skipped" in w.lower() for w in stereo_plan.warnings)

    # 5.1 surround gets normalized '<' pan + alimiter even when hygiene_tags=False
    surround_plan = media_studio_pipeline.build_studio_plan(
        dialogue_boost_downmix=True,
        audio_streams=[{"channels": 6}],
        hygiene_tags=False,
    )
    assert any("pan=stereo|FL<" in f and "alimiter=" in f for f in surround_plan.audio_filters)

    # MP4 + bitmap subs without burn-in emits -sn with ZERO conflicting subtitle metadata/disposition
    bm_drop = media_studio_pipeline.build_studio_plan(
        container="mp4",
        hygiene_tags=True,
        subtitle_streams=[{"codec_name": "hdmv_pgs_subtitle", "tags": {"language": "eng"}, "disposition": {"default": 1}}],
    )
    assert "-sn" in bm_drop.subtitle_args
    assert not any(a.startswith("-metadata:s:s:") for a in bm_drop.metadata_args)
    assert not any(a.startswith("-disposition:s:") for a in bm_drop.disposition_args)

    # MP4 + bitmap subs with burn_subtitles=True or preserve_subtitles=True NEVER emits -sn
    bm_burn = media_studio_pipeline.build_studio_plan(
        container="mp4",
        hygiene_tags=True,
        burn_subtitles=True,
        subtitle_streams=[{"codec_name": "hdmv_pgs_subtitle", "tags": {"language": "eng"}}],
    )
    assert "-sn" not in bm_burn.subtitle_args


# ---------------------------------------------------------------------------
# LOW-19: alerts_hub._last_sent bounded cap + wrapped_report flag & GiB units
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_low19_alerts_last_sent_bounded_and_wrapped_flag_and_gib(monkeypatch):
    alerts_hub.reset_memory()
    try:
        # Insert more than MAX_COOLDOWN_ENTRIES active entries -> map stays capped
        for i in range(alerts_hub.MAX_COOLDOWN_ENTRIES + 120):
            alerts_hub._record_sent((f"rule-{i}", "oom_storm"), 1000.0 + i * 0.01, 3600)
        assert len(alerts_hub._last_sent) <= alerts_hub.MAX_COOLDOWN_ENTRIES

        # Advance time beyond expiry -> expired entries are pruned
        alerts_hub._record_sent(("fresh", "oom_storm"), 9000.0, 300)
        assert len(alerts_hub._last_sent) == 1
    finally:
        alerts_hub.reset_memory()

    # wrapped_cmd respects _bot.wrapped_report_enabled
    monkeypatch.setattr(conf, "wrapped_report_enabled", False, raising=False)
    monkeypatch.setattr(_bot, "wrapped_report_enabled", False, raising=False)
    monkeypatch.setattr("bot.utils.msg_utils.user_is_owner", lambda uid: True)
    ev = SimpleNamespace(sender_id=1, chat_id=1, reply=AsyncMock())
    await wrapped_report.wrapped_cmd(ev, "weekly")
    ev.reply.assert_awaited_once()
    assert "disabled" in ev.reply.call_args[0][0].lower()

    # Binary GiB unit consistency (1024**3 == 1.00 GiB)
    now = 1_800_000_000.0
    stats = wrapped_report.build_wrapped_stats(
        "weekly",
        records=[
            {
                "name": "gib_clip.mkv",
                "input_bytes": 2 * (1024**3),
                "output_bytes": 1 * (1024**3),
                "timestamp": now - 60,
            }
        ],
        now_ts=now,
    )
    assert stats["saved_gib"] == 1.0
    assert stats["input_gib"] == 2.0
    assert stats["output_gib"] == 1.0
    label, amount = wrapped_report._storage_label(stats)
    assert label == "STORAGE SAVED" and "1.00 GiB" in amount


# ---------------------------------------------------------------------------
# R-01: Monotonic persistence ordering, mirror failure propagation & RBAC retry
# ---------------------------------------------------------------------------


def test_r01_multithreaded_commit_race_prevents_stale_mongo_overwrite(tmp_path, monkeypatch):
    import threading

    from bot.utils.persistence_compat import safe_pickle_loads

    st = sqlite_state.State(str(tmp_path / "r01_race.sqlite3"), {})
    t1_ready_to_mirror = threading.Event()
    t1_proceed = threading.Event()
    t2_mirrored = threading.Event()
    mongo_docs: dict[str, dict] = {}

    class FakeFilterDB:
        def update_one(self, query, update, upsert=False):
            doc_id = query["_id"]
            base = dict(mongo_docs.get(doc_id) or {"_id": doc_id})
            base.update(update.get("$set") or {})
            mongo_docs[doc_id] = base

    orig_mirror = db_utils.mirror_state_stores

    def controlled_mirror(stores, *, raise_on_error=False, _seqs=None):
        api_keys_val = stores.get("api_keys") or {}
        if api_keys_val.get("k1", {}).get("revoked") is False:
            # Thread 1 finished SQLite write and released _local_db_lock, now paused before Mongo write.
            t1_ready_to_mirror.set()
            assert t1_proceed.wait(timeout=5.0)
        res = orig_mirror(stores, raise_on_error=raise_on_error, _seqs=_seqs)
        if api_keys_val.get("k1", {}).get("revoked") is True:
            t2_mirrored.set()
        return res

    prev_state = local_db_utils._state
    prev_closed = local_db_utils._sqlite_closed
    try:
        local_db_utils._state = st
        local_db_utils._sqlite_closed = False
        monkeypatch.setattr(db_utils, "database", "mongodb://synthetic/test", raising=False)
        monkeypatch.setattr(db_utils, "filterdb", FakeFilterDB(), raising=False)
        monkeypatch.setattr(db_utils, "mirror_state_stores", controlled_mirror)

        results: dict[str, bool] = {}

        def worker1():
            results["t1"] = local_db_utils._commit(api_keys={"k1": {"revoked": False}})

        def worker2():
            assert t1_ready_to_mirror.wait(timeout=5.0)
            results["t2"] = local_db_utils._commit(api_keys={"k1": {"revoked": True}})
            t1_proceed.set()

        th1 = threading.Thread(target=worker1)
        th2 = threading.Thread(target=worker2)
        th1.start()
        th2.start()
        th1.join(timeout=10.0)
        th2.join(timeout=10.0)

        assert results == {"t1": True, "t2": True}
        assert t2_mirrored.is_set()
        raw_blob = mongo_docs[bot_id]["api_keys"]
        persisted = safe_pickle_loads(raw_blob)
        # Thread 1's older revoked=False snapshot MUST NEVER overwrite Thread 2's revoked=True write!
        assert persisted == {"k1": {"revoked": True}}
        assert st.read("api_keys") == {"k1": {"revoked": True}}
    finally:
        local_db_utils._state = prev_state
        local_db_utils._sqlite_closed = prev_closed
        st.close()


def test_r01_failing_mongo_mirror_propagates_false_from_commit_and_auth_write(tmp_path, monkeypatch):
    st = sqlite_state.State(str(tmp_path / "r01_fail.sqlite3"), {})
    standalone = sqlite_state.State(str(tmp_path / "r01_auth.sqlite3"), {})

    class FailingFilterDB:
        def update_one(self, query, update, upsert=False):
            raise OSError("synthetic mongo outage")

    prev_state = local_db_utils._state
    prev_closed = local_db_utils._sqlite_closed
    try:
        local_db_utils._state = st
        local_db_utils._sqlite_closed = False
        monkeypatch.setattr(db_utils, "database", "mongodb://synthetic/test", raising=False)
        monkeypatch.setattr(db_utils, "filterdb", FailingFilterDB(), raising=False)

        assert local_db_utils._commit(api_keys={"k1": {"id": "k1", "revoked": False}}) is False

        auth_obj = web_auth.Auth()
        auth_obj.db = standalone
        assert auth_obj.write({"sess1": {"expires_at": 9999999999.0}}) is False
    finally:
        local_db_utils._state = prev_state
        local_db_utils._sqlite_closed = prev_closed
        st.close()
        standalone.close()


def test_r01_transient_mongo_read_error_never_poisons_rbac_loaded(monkeypatch):
    rbac.reset_memory(clear_loaded=True)
    failing = True
    existing_token = "enc_deadbeef0001_supersecretvalue123456"
    saved = {
        "deadbeef0001": {
            "id": "deadbeef0001",
            "label": "existing",
            "role": "viewer",
            "token_hash": rbac._digest(existing_token),
            "created_at": 100.0,
            "expires_at": None,
            "last_used_at": None,
            "revoked": False,
        }
    }

    def flaky_read(name, default=None):
        if failing:
            raise OSError("transient mongo timeout")
        return dict(saved) if name == rbac.STORE_KEY else default

    commit_mock = MagicMock(return_value=True)
    monkeypatch.setattr(local_db_utils, "_get_state_status", lambda: (None, False))
    monkeypatch.setattr(db_utils, "is_mongo_store_active", lambda: True)
    monkeypatch.setattr(db_utils, "read_mongo_store", flaky_read)
    monkeypatch.setattr(local_db_utils, "_commit", commit_mock)
    try:
        assert rbac.verify_key(existing_token) is None
        assert rbac._loaded is False
        with pytest.raises(RuntimeError, match="unavailable"):
            rbac.create_key("new-key", role="viewer")
        commit_mock.assert_not_called()
        assert rbac._loaded is False

        # Once backend recovers, existing key hydrates and subsequent create_key preserves it.
        failing = False
        verified = rbac.verify_key(existing_token)
        assert verified is not None and verified["id"] == "deadbeef0001"
        assert rbac._loaded is True
        created = rbac.create_key("second-key", role="operator")
        committed = commit_mock.call_args.kwargs[rbac.STORE_KEY]
        assert set(committed) == {"deadbeef0001", created["id"]}
    finally:
        rbac.reset_memory(clear_loaded=True)


# ---------------------------------------------------------------------------
# R-02: RBAC dynamic matrix (GET/HEAD/POST), lock-free reads, 32-key pruning,
#       strict input validation, Mini App logout SameSite & live CSP toggle
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r02_dynamic_rbac_route_matrix_get_head_post_and_unknown_routes(monkeypatch):
    rbac.reset_memory()
    monkeypatch.setattr(_bot, "rbac_enabled", True, raising=False)
    with patch("bot.utils.local_db_utils._commit", return_value=True):
        admin_k = rbac.create_key("adm", role="admin", ttl_days=7)
        op_k = rbac.create_key("op", role="operator", ttl_days=7)
        view_k = rbac.create_key("vw", role="viewer", ttl_days=7)
        ing_k = rbac.create_key("ing", role="ingest", ttl_days=7)

        async with TestClient(TestServer(create_app(SECRET))) as client:
            # Anonymous denied 401
            assert (await client.get("/api/overview")).status == 401
            assert (await client.head("/api/overview")).status == 401

            # HEAD mirrors GET RBAC permissions identically
            for hdr, exp_ov, exp_q, exp_set in (
                ({"Authorization": f"Bearer {admin_k['token']}"}, 200, 200, 200),
                ({"Authorization": f"Bearer {op_k['token']}"}, 200, 200, 403),
                ({"Authorization": f"Bearer {view_k['token']}"}, 200, 200, 403),
                ({"Authorization": f"Bearer {ing_k['token']}"}, 200, 403, 403),
            ):
                assert (await client.head("/api/overview", headers=hdr)).status == exp_ov
                assert (await client.head("/api/queue", headers=hdr)).status == exp_q
                assert (await client.head("/api/settings", headers=hdr)).status == exp_set

            # Viewer cannot access any admin GET or POST route
            v_hdr = {"Authorization": f"Bearer {view_k['token']}"}
            for admin_get in (
                "/api/auth/sessions",
                "/api/backup/download",
                "/api/ops",
                "/api/settings",
                "/api/webhooks",
                "/api/alerts",
                "/api/keys",
            ):
                assert (await client.get(admin_get, headers=v_hdr)).status == 403, admin_get

            # Operator has enqueue scope; unknown path & unknown method fail closed (403) even for admin
            assert rbac.role_allows("operator", rbac.required_permission("POST", "/api/queue/enqueue")) is True
            a_hdr = {"Authorization": f"Bearer {admin_k['token']}"}
            assert (await client.get("/api/unmapped_secret_route", headers=a_hdr)).status == 403
            assert (await client.delete("/api/settings", headers=a_hdr)).status == 403
    rbac.reset_memory()


def test_r02_lock_free_verify_key_during_slow_commit(monkeypatch):
    import threading

    rbac.reset_memory()
    in_commit = threading.Event()
    release_commit = threading.Event()
    slow = False

    def fake_commit(**stores):
        if slow:
            in_commit.set()
            assert release_commit.wait(timeout=5.0)
        return True

    monkeypatch.setattr(local_db_utils, "_commit", fake_commit)
    monkeypatch.setattr(local_db_utils, "_get_state_status", lambda: (None, False))
    monkeypatch.setattr(db_utils, "is_mongo_store_active", lambda: False)
    try:
        k1 = rbac.create_key("fast-key", role="viewer", ttl_days=7)
        rbac._loaded = True
        slow = True
        creator = threading.Thread(target=lambda: rbac.create_key("slow-key", role="viewer", ttl_days=7))
        creator.start()
        assert in_commit.wait(timeout=5.0)
        # While create_key is blocked inside _commit, verify_key & is_key_active MUST NOT block!
        verified = rbac.verify_key(k1["token"])
        assert verified is not None and verified["id"] == k1["id"]
        assert rbac.is_key_active(k1["id"]) is True
        release_commit.set()
        creator.join(timeout=5.0)
    finally:
        release_commit.set()
        rbac.reset_memory()


def test_r02_32_revoked_plus_33rd_active_key_survives_restart(tmp_path):
    st = sqlite_state.State(str(tmp_path / "r02_keys.sqlite3"), {})
    prev_state = local_db_utils._state
    prev_closed = local_db_utils._sqlite_closed
    try:
        local_db_utils._state = st
        local_db_utils._sqlite_closed = False
        rbac.reset_memory(clear_loaded=True)
        for idx in range(rbac.MAX_KEYS):
            created = rbac.create_key(f"old-{idx}", role="viewer", ttl_days=7, now=1000.0 + idx)
            assert rbac.revoke_key(created["id"]) is True
        active_33 = rbac.create_key("active-33", role="operator", ttl_days=7, now=2000.0)

        # Simulate process restart: wipe memory, reload from SQLite
        rbac.reset_memory(clear_loaded=True)
        verified = rbac.verify_key(active_33["token"], now=2001.0)
        assert verified is not None and verified["id"] == active_33["id"]
        assert verified["role"] == "operator"
    finally:
        rbac.reset_memory(clear_loaded=True)
        local_db_utils._state = prev_state
        local_db_utils._sqlite_closed = prev_closed
        st.close()


@pytest.mark.asyncio
async def test_r02_input_validation_webapp_float_uid_logout_samesite_and_csp_toggle(monkeypatch):
    # Strict create_key validation
    for bad_label in (123, True, ["x"], {"a": 1}):
        with pytest.raises(ValueError):
            rbac.create_key(bad_label, role="viewer")
    for bad_ttl in (True, False, 1.5, float("nan"), float("inf"), 0, 3651, "7"):
        with pytest.raises(ValueError):
            rbac.create_key("valid-label", role="viewer", ttl_days=bad_ttl)

    # Strict verify_init_data user.id validation (reject float 777.9, bool, non-positive)
    token = "123456:R02-TOKEN"
    for bad_uid in (777.9, 777.0, True, False, 0, -777, "777"):
        init = _sign_init_data(token, {"id": bad_uid})
        with pytest.raises(ValueError):
            telegram_webapp.verify_init_data(init, token, owner_raw="777")

    # Live CSP toggle: conf=True + _bot=False MUST revert CSP to frame-ancestors 'none'
    monkeypatch.setattr(conf, "BOT_TOKEN", token, raising=False)
    monkeypatch.setattr(conf, "OWNER", "777", raising=False)
    monkeypatch.setattr(conf, "telegram_webapp_enabled", True, raising=False)
    monkeypatch.setattr(_bot, "telegram_webapp_enabled", False, raising=False)
    monkeypatch.setenv("TRUSTED_PROXIES", "127.0.0.1/32,::1/128")

    async with TestClient(TestServer(create_app(SECRET))) as client:
        r_off = await client.get("/healthz")
        assert "frame-ancestors 'none'" in r_off.headers.get("Content-Security-Policy", "")

        # Enable at runtime -> CSP allows Telegram framing & HTTPS /logout uses SameSite=None
        monkeypatch.setattr(_bot, "telegram_webapp_enabled", True, raising=False)
        r_on = await client.get("/healthz")
        assert "https://web.telegram.org" in r_on.headers.get("Content-Security-Policy", "")

        r_logout = await dashboard_post(client,
            "/logout",
            headers={**AUTH, "X-Forwarded-Proto": "https", "Origin": str(client.make_url("/").origin().with_scheme("https"))},
        )
        assert r_logout.status == 200
        set_cookie = r_logout.headers.get("Set-Cookie", "")
        assert "samesite=none" in set_cookie.lower()
        assert "secure" in set_cookie.lower()


# ---------------------------------------------------------------------------
# R-03: Real yt-dlp loopback DASH download without subprocess + merge stderr/reap
# ---------------------------------------------------------------------------


def test_r03_real_ytdlp_loopback_dash_download_without_subprocess(tmp_path):
    import http.server
    import subprocess
    import threading

    yt_dlp = pytest.importorskip("yt_dlp")
    from yt_dlp.networking._urllib import RedirectHandler, UrllibRH

    class _DashHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            payload = b"V" * 4096 if self.path == "/v.mp4" else b"A" * 2048
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            return

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _DashHandler)
    port = srv.server_address[1]
    srv_thread = threading.Thread(target=srv.serve_forever, daemon=True)
    srv_thread.start()
    orig_cwd = os.getcwd()
    try:
        os.chdir(tmp_path)
        ytdlp_worker._install_parent_deferred_merger()
        # Audit hook still blocks subprocess.Popen strictly
        with pytest.raises(PermissionError):
            ytdlp_worker.audit("subprocess.Popen", (["ffmpeg"],))

        guarded_cls = ytdlp_worker._make_guarded_cls(
            RedirectHandler, UrllibRH, yt_dlp.YoutubeDL, height_cap=1080, mode="download"
        )
        opts = ytdlp_worker._base_ydl_opts({})
        opts.update({"outtmpl": "media.%(ext)s", "fixup": "never", "noprogress": True})
        dash_info = {
            "id": "dash_probe",
            "title": "Loopback DASH",
            "ext": "mp4",
            "extractor": "generic",
            "requested_formats": [
                {
                    "format_id": "137",
                    "url": f"http://127.0.0.1:{port}/v.mp4",
                    "ext": "mp4",
                    "vcodec": "avc1",
                    "acodec": "none",
                    "height": 720,
                    "protocol": "https",
                },
                {
                    "format_id": "140",
                    "url": f"http://127.0.0.1:{port}/a.m4a",
                    "ext": "m4a",
                    "vcodec": "none",
                    "acodec": "mp4a",
                    "protocol": "https",
                },
            ],
        }
        with (
            patch.object(ytdlp_worker, "authorize", lambda _u: None),
            patch.object(subprocess, "Popen", side_effect=AssertionError("subprocess forbidden")),
            guarded_cls(opts) as ydl,
        ):
            ydl.process_info(dash_info)
            assert len(ydl.deferred_merge_files) == 2
            paths = [p for p, _ in ydl.deferred_merge_files]
            assert all((tmp_path / p).is_file() and (tmp_path / p).stat().st_size > 0 for p in paths)
    finally:
        os.chdir(orig_cwd)
        srv.shutdown()
        srv.server_close()
        srv_thread.join(timeout=5.0)


@pytest.mark.asyncio
async def test_r03_merge_streams_surfaces_stderr_tail_and_reaps_on_cancel(tmp_path, monkeypatch):
    import sys

    v_file = tmp_path / "v.mp4"
    a_file = tmp_path / "a.m4a"
    v_file.write_bytes(b"video-bytes")
    a_file.write_bytes(b"audio-bytes")
    files = [
        {"path": "v.mp4", "vcodec": "h264", "acodec": "none"},
        {"path": "a.m4a", "vcodec": "none", "acodec": "aac"},
    ]

    # 1. Failing muxer emitting >100 KiB stderr -> drained without deadlock and tail surfaced
    noisy_script = (
        "import sys; sys.stderr.write('X' * 110000 + '\\nSYNTHETIC_MUX_ERR_TAIL\\n'); "
        "sys.stderr.flush(); sys.exit(1)"
    )
    monkeypatch.setattr(
        ytdlp_utils, "_build_merge_argv", lambda _entries, _out: [sys.executable, "-c", noisy_script]
    )
    with pytest.raises(RuntimeError, match="SYNTHETIC_MUX_ERR_TAIL"):
        await ytdlp_utils._merge_streams(files, tmp_path, reserve=0)

    # 2. Cancellation mid-merge kills and reaps child process cleanly
    spawned = []
    orig_exec = asyncio.create_subprocess_exec

    async def capture_exec(*args, **kwargs):
        proc = await orig_exec(*args, **kwargs)
        spawned.append(proc)
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", capture_exec)
    monkeypatch.setattr(
        ytdlp_utils,
        "_build_merge_argv",
        lambda _entries, _out: [sys.executable, "-c", "import time; time.sleep(30)"],
    )
    task = asyncio.create_task(ytdlp_utils._merge_streams(files, tmp_path, reserve=0))
    for _ in range(50):
        if spawned:
            break
        await asyncio.sleep(0.05)
    assert spawned, "Expected merge child process to start"
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert spawned[0].returncode is not None


# ---------------------------------------------------------------------------
# R-04: Alerts Hub windowing, lock-free notify, failed delete & restart reload
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r04_alerts_window_lock_free_delete_and_restart(tmp_path, monkeypatch):
    from bot import config_lock
    from bot.workers.auto import transcode, transcode_retry

    st = sqlite_state.State(str(tmp_path / "r04_alerts.sqlite3"), {})
    prev_state = local_db_utils._state
    prev_closed = local_db_utils._sqlite_closed
    try:
        local_db_utils._state = st
        local_db_utils._sqlite_closed = False
        alerts_hub.reset_memory(clear_loaded=True)
        monkeypatch.setattr(_bot, "alerts_hub_enabled", True, raising=False)

        # Persist rule, simulate restart, verify reload preserves rule
        await alerts_hub.change(
            "save",
            {"name": "tg-r04", "channel": "telegram", "events": ["oom_storm", "encode_failure_burst"], "cooldown_sec": 300},
        )
        alerts_hub.reset_memory(clear_loaded=True)
        snap = await alerts_hub.loaded_snapshot()
        assert [row["name"] for row in snap["items"]] == ["tg-r04"]

        # Record cooldown, fail delete commit -> cooldown & rule MUST remain intact
        alerts_hub._record_sent(("tg-r04", "oom_storm"), 500.0, 300)
        with (
            patch.object(local_db_utils, "_commit", return_value=False),
            pytest.raises(Exception, match="unavailable"),
        ):
            await alerts_hub.change("delete", {"name": "tg-r04"})
        assert ("tg-r04", "oom_storm") in alerts_hub._last_sent
        assert "tg-r04" in alerts_hub._rules

        # Historical failures (>1h old) must NOT trigger burst/OOM alerts, and config_lock is unlocked during notify
        now_ts = 10_000.0
        old_rows = [{"timestamp": now_ts - 4000.0, "category": "OOM"} for _ in range(5)]
        monkeypatch.setattr(_bot, "failed_jobs", old_rows, raising=False)
        monkeypatch.setattr(transcode, "_record_failed_job", lambda *a, **kw: {"name": "clip.mkv"})
        monkeypatch.setattr(transcode.time, "time", lambda: now_ts)
        seen_metrics: list[tuple[bool, dict]] = []

        async def capture_notify(metrics):
            seen_metrics.append((config_lock.locked(), dict(metrics)))
            return 0

        monkeypatch.setattr(alerts_hub, "evaluate_and_notify", capture_notify)
        await transcode_retry.record_failure((1, 2), "clip.mkv", "oom", err_type="ENCODE")
        assert len(seen_metrics) == 1
        lock_held, metrics = seen_metrics[0]
        assert lock_held is False
        assert metrics["recent_failures"] == 0
        assert metrics["oom_events_recent"] == 0
        assert alerts_hub.detect_conditions(metrics) == []
    finally:
        alerts_hub.reset_memory(clear_loaded=True)
        local_db_utils._state = prev_state
        local_db_utils._sqlite_closed = prev_closed
        st.close()


# ---------------------------------------------------------------------------
# R-05: OverlayFS _same_atomic_rename_device (same-dev, O_TMPFILE, EOPNOTSUPP, EXDEV)
# ---------------------------------------------------------------------------


def test_r05_overlayfs_same_atomic_rename_device_matrix(tmp_path, monkeypatch):
    import errno
    import stat as _stat

    from bot.workers.downloaders.dl_helpers import PrefetchManager

    ready_dir = tmp_path / "prefetch"
    target_dir = tmp_path / "downloads"
    ready_dir.mkdir()
    target_dir.mkdir()
    ready_file = ready_dir / "item.mkv"
    ready_file.write_bytes(b"ok")

    def _mkstat(dev: int):
        return SimpleNamespace(st_dev=dev, st_mode=_stat.S_IFREG | 0o600, st_size=2)

    # 1. Standard same-device
    assert PrefetchManager._same_atomic_rename_device(
        str(ready_file), str(target_dir), _mkstat(10), _mkstat(10)
    ) is True

    # 2. Simulated OverlayFS: file.st_dev=20 != dir.st_dev=10, both dirs on dev=10, O_TMPFILE fstat.st_dev=20
    closed_fds: list[int] = []
    with monkeypatch.context() as mp:
        mp.setattr(os, "O_TMPFILE", 0o20000000, raising=False)
        mp.setattr(os, "stat", lambda p, *a, **kw: _mkstat(10))
        mp.setattr(os, "open", lambda path, flags, mode=0o600: 999)
        mp.setattr(os, "fstat", lambda fd: _mkstat(20))
        mp.setattr(os, "close", lambda fd: closed_fds.append(fd))
        assert PrefetchManager._same_atomic_rename_device(
            str(ready_file), str(target_dir), _mkstat(20), _mkstat(10)
        ) is True
        assert closed_fds == [999]

        # 3. O_TMPFILE unsupported (EOPNOTSUPP) -> safe fail-closed False
        mp.setattr(
            os, "open", lambda path, flags, mode=0o600: (_ for _ in ()).throw(OSError(errno.EOPNOTSUPP, "unsupported"))
        )
        assert PrefetchManager._same_atomic_rename_device(
            str(ready_file), str(target_dir), _mkstat(20), _mkstat(10)
        ) is False

        # 4. Genuine cross-device (ready_dir on dev=30 != target_dir on dev=10) -> False
        mp.setattr(os, "stat", lambda p, *a, **kw: _mkstat(30))
        assert PrefetchManager._same_atomic_rename_device(
            str(ready_file), str(target_dir), _mkstat(20), _mkstat(10)
        ) is False


# ---------------------------------------------------------------------------
# R-06: Workflow ReDoS on ANY field + settings.js apiKeysPanel revoke DOM
# ---------------------------------------------------------------------------


def test_r06_workflow_redos_rejected_on_any_field_and_settings_revoke_dom():
    import shutil
    import subprocess

    for field in ("codec", "category", "name_regex", "container"):
        with pytest.raises(ValueError):
            workflow_engine.validate_condition({"field": field, "op": "matches", "value": "(a+)+$"})

    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required")
    js_probe = r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const src = fs.readFileSync("bot/web/js/views/settings.js", "utf8");
const start = src.indexOf("async function apiKeysPanel()");
const end = src.indexOf("\nexport {", start);
const makeEl = (tag, cls = "", text = "") => {
 const node = {
  tag, cls, textContent: text, children: [], disabled: false, parent: null,
  append(...kids) { for (const k of kids) { k.parent = node; node.children.push(k); } },
  remove() { if (node.parent) node.parent.children = node.parent.children.filter(c => c !== node); },
 };
 return node;
};
const calls = [];
let confirmed = false;
const ctx = vm.createContext({
 el: makeEl,
 btn: (text, click, cls) => Object.assign(makeEl("button", cls, text), { click }),
 toast: () => {},
 confirmDialog: async options => { assert.equal(options.danger, true); return confirmed; },
 req: async (path, body) => {
  calls.push({ path, body });
  if (path === "/api/keys") {
   return { enabled: true, items: [{ id: "k1", label: "ci-bot", role: "viewer", revoked: false }] };
  }
  return { ok: true };
 },
});
vm.runInContext(src.slice(start, end) + "\nthis.apiKeysPanel = apiKeysPanel;", ctx);
(async () => {
 const card = await ctx.apiKeysPanel();
 const list = card.children.find(c => c.cls === "keys-list");
 const row = list.children[0];
 const [labelSpan, revokeBtn] = row.children;
 assert.equal(labelSpan.textContent, "ci-bot (viewer)");
 await revokeBtn.click();
 assert.equal(calls.some(c => c.path === "/api/keys/revoke"), false);
 confirmed = true;
 await revokeBtn.click();
 assert.equal(calls.some(c => c.path === "/api/keys/revoke" && c.body.id === "k1"), true);
 assert.equal(labelSpan.textContent, "ci-bot (viewer) [revoked]");
 assert.equal(row.children.includes(revokeBtn), false);
})().catch(err => { console.error(err); process.exitCode = 1; });
"""
    subprocess.run([node, "-e", js_probe], cwd=str(REPO_ROOT), check=True, timeout=10)


# ---------------------------------------------------------------------------
# R-07 & R-08: Pinned FFmpeg SHA-256, upper-bounded deps, CI Node 22 & 7 shards
# ---------------------------------------------------------------------------


def test_r07_r08_supply_chain_pinned_ffmpeg_ci_node22_and_7_shard_coverage():
    import importlib.util

    df = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "/releases/download/latest/" not in df
    assert "sha256sum -c" in df
    assert "FFMPEG_SHA256_64=" in df and "FFMPEG_SHA256_ARM64=" in df
    assert "USER appuser" in df

    reqs = [
        ln.split("#", 1)[0].strip()
        for ln in (REPO_ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines()
        if ln.split("#", 1)[0].strip()
    ]
    for req in reqs:
        assert ("==" in req) or ("<" in req), f"Missing upper bound in requirements.txt: {req}"

    ci_yml = (REPO_ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    node_setup_idx = ci_yml.index("actions/setup-node@")
    node_check_idx = ci_yml.index("node --check")
    assert node_setup_idx < node_check_idx
    assert "node-version: '22'" in ci_yml

    spec = importlib.util.spec_from_file_location("ci_shard", str(REPO_ROOT / "scripts/ci_shard.py"))
    ci_shard = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ci_shard)
    all_test_files = sorted(f"tests/{p.name}" for p in (REPO_ROOT / "tests").glob("test_*.py"))
    fake_nodeids = [f"{mod}::test_case" for mod in all_test_files]
    shards = ci_shard.partition_modules(fake_nodeids, 7, ci_shard.load_timings(REPO_ROOT / "scripts/ci_shard_timings.json"))
    assert len(shards) == 7
    union = set().union(*shards)
    assert union == set(all_test_files)
    assert sum(len(s) for s in shards) == len(all_test_files)


# ---------------------------------------------------------------------------
# Startup MongoDB hydration failure preservation (Codex P2 on before.py:269)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_startup_mongo_hydration_failure_preserves_remote_state_until_recovery(
    tmp_path, monkeypatch
):
    import pickle

    from bot.startup.before import load_mongo_media_os_stores
    from bot.utils.persistence_compat import safe_pickle_loads

    existing_token = "enc_aabbccddeeff_existingremotevalue999"
    remote_api_keys = {
        "aabbccddeeff": {
            "id": "aabbccddeeff",
            "label": "remote-key",
            "role": "viewer",
            "token_hash": rbac._digest(existing_token),
            "created_at": 100.0,
            "expires_at": None,
            "last_used_at": None,
            "revoked": False,
        }
    }
    remote_workflows = [
        {
            "id": "remote-wf",
            "name": "Remote WF",
            "trigger": "on_probe",
            "enabled": True,
            "priority": 10,
            "condition": {"field": "height", "op": ">=", "value": 1080},
            "actions": [{"type": "select_preset", "params": {"preset": "hevc_bal"}}],
        }
    ]
    remote_alerts = {
        "remote-alert": {
            "name": "remote-alert",
            "channel": "telegram",
            "target": "owner_dm",
            "events": ["oom_storm"],
            "enabled": True,
            "cooldown_sec": 300,
            "secret": "",
        }
    }

    class FlakyFilterDB:
        def __init__(self):
            self.fail_stores: set[str] = {"api_keys", "workflows", "alerts_hub"}
            self.docs: dict[str, dict] = {
                bot_id: {
                    "_id": bot_id,
                    "api_keys": pickle.dumps(remote_api_keys),
                    "workflows": pickle.dumps(remote_workflows),
                    "alerts_hub": pickle.dumps(remote_alerts),
                    # webhooks intentionally absent (genuinely empty remote store)
                }
            }
            self.update_calls: list[dict] = []
            self.lock_free_during_retry: list[bool] = []

        def find_one(self, query, projection=None):
            requested = [k for k in (projection or {}) if k != "_id"]
            if len(requested) == 1:
                store = requested[0]
                # Prove _local_db_lock is NOT held during MongoDB network I/O
                acquired_from_other = []

                def _probe_lock():
                    got = local_db_utils._local_db_lock.acquire(blocking=False)
                    if got:
                        local_db_utils._local_db_lock.release()
                    acquired_from_other.append(got)

                probe_t = threading.Thread(target=_probe_lock)
                probe_t.start()
                probe_t.join(timeout=5.0)
                self.lock_free_during_retry.append(bool(acquired_from_other and acquired_from_other[0]))
                if store in self.fail_stores:
                    raise OSError(f"synthetic MongoDB timeout for {store}")
            doc = self.docs.get(query.get("_id"))
            if doc is None:
                return None
            if isinstance(projection, dict):
                return {k: doc[k] for k in projection if k in doc}
            return dict(doc)

        def update_one(self, query, update, upsert=False):
            doc_id = query["_id"]
            changes = dict(update.get("$set") or {})
            self.update_calls.append(changes)
            base = dict(self.docs.get(doc_id) or {"_id": doc_id})
            base.update(changes)
            self.docs[doc_id] = base

    fake_db = FlakyFilterDB()
    st = sqlite_state.State(str(tmp_path / "hydration_p2.sqlite3"), {})
    prev_state = local_db_utils._state
    prev_closed = local_db_utils._sqlite_closed
    try:
        local_db_utils._state = st
        local_db_utils._sqlite_closed = False
        local_db_utils._unhydrated_mongo_stores.clear()
        monkeypatch.setattr(db_utils, "database", "mongodb://synthetic/p2", raising=False)
        monkeypatch.setattr(db_utils, "filterdb", fake_db, raising=False)

        rbac.reset_memory(clear_loaded=True)
        workflow_engine.reset_memory(clear_loaded=True)
        alerts_hub.reset_memory(clear_loaded=True)

        # 1. Startup hydration hits transient MongoDB errors for api_keys/workflows/alerts_hub,
        # while genuinely empty remote stores (e.g. webhooks) succeed cleanly.
        load_mongo_media_os_stores(fake_db)
        assert local_db_utils.is_store_unhydrated("api_keys") is True
        assert local_db_utils.is_store_unhydrated("workflows") is True
        assert local_db_utils.is_store_unhydrated("alerts_hub") is True
        assert local_db_utils.is_store_unhydrated("webhooks") is False

        # Genuinely empty remote store reads default and commits normally.
        assert local_db_utils.read_store("webhooks", {}) == {}
        assert local_db_utils._commit(webhooks={"wh1": {"url": "https://example.com"}}) is True
        await db_utils.flush_mongo_mirrors(timeout=5.0)
        assert safe_pickle_loads(fake_db.docs[bot_id]["webhooks"]) == {
            "wh1": {"url": "https://example.com"}
        }
        fake_db.update_calls.clear()

        # 2. While MongoDB is still failing: read_store retries MongoDB (without holding
        # _local_db_lock) and propagates errors; consumers NEVER mark _loaded = True.
        with pytest.raises(OSError, match="api_keys"):
            local_db_utils.read_store("api_keys", None)
        assert all(fake_db.lock_free_during_retry)
        assert rbac.verify_key(existing_token) is None
        assert rbac._loaded is False
        with pytest.raises(RuntimeError, match="unavailable"):
            rbac.create_key("should-fail", role="viewer")
        assert rbac._loaded is False

        with pytest.raises(RuntimeError):
            workflow_engine.list_workflows(include_legacy=False)
        assert workflow_engine._loaded is False

        with pytest.raises(RuntimeError):
            await alerts_hub.loaded_snapshot()
        assert alerts_hub._loaded is False

        # Direct _commit on an unhydrated store MUST fail closed and NEVER touch MongoDB or SQLite.
        assert local_db_utils._commit(api_keys={"clobber": {"id": "clobber"}}) is False
        assert fake_db.update_calls == []
        assert st.read("api_keys", None) is None

        # 3. Once MongoDB recovers, read_store hydrates remote state into SQLite, clears the
        # unhydrated mark, and subsequent writes preserve existing remote keys + add the new one.
        fake_db.fail_stores.clear()
        hydrated = local_db_utils.read_store("api_keys", None)
        assert hydrated == remote_api_keys
        assert local_db_utils.is_store_unhydrated("api_keys") is False
        assert st.read("api_keys") == remote_api_keys

        verified = rbac.verify_key(existing_token)
        assert verified is not None and verified["id"] == "aabbccddeeff"
        assert rbac._loaded is True

        created = rbac.create_key("new-after-recovery", role="operator")
        await db_utils.flush_mongo_mirrors(timeout=5.0)
        assert set(st.read("api_keys")) == {"aabbccddeeff", created["id"]}
        assert set(safe_pickle_loads(fake_db.docs[bot_id]["api_keys"])) == {
            "aabbccddeeff",
            created["id"],
        }

        # Sibling stores (workflows, alerts_hub) also hydrate cleanly upon recovery.
        assert [wf["id"] for wf in workflow_engine.list_workflows(include_legacy=False)] == ["remote-wf"]
        assert local_db_utils.is_store_unhydrated("workflows") is False
        alert_snap = await alerts_hub.loaded_snapshot()
        assert [row["name"] for row in alert_snap["items"]] == ["remote-alert"]
        assert local_db_utils.is_store_unhydrated("alerts_hub") is False
    finally:
        rbac.reset_memory(clear_loaded=True)
        workflow_engine.reset_memory(clear_loaded=True)
        alerts_hub.reset_memory(clear_loaded=True)
        local_db_utils._unhydrated_mongo_stores.clear()
        local_db_utils._state = prev_state
        local_db_utils._sqlite_closed = prev_closed
        st.close()


def test_startup_mongo_corrupt_payload_marks_unhydrated_and_close_clears_tracking(
    tmp_path, monkeypatch
):
    from bot.startup.before import load_db

    class CorruptFilterDB:
        def find_one(self, query, projection=None):
            return {"api_keys": b"not-a-valid-pickle-stream"}

    st = sqlite_state.State(str(tmp_path / "corrupt_p2.sqlite3"), {})
    prev_state = local_db_utils._state
    prev_closed = local_db_utils._sqlite_closed
    try:
        local_db_utils._state = st
        local_db_utils._sqlite_closed = False
        local_db_utils._unhydrated_mongo_stores.clear()
        monkeypatch.setattr(db_utils, "database", "mongodb://synthetic/corrupt", raising=False)
        monkeypatch.setattr(db_utils, "filterdb", CorruptFilterDB(), raising=False)

        load_db(CorruptFilterDB(), "api_keys", None, "state_store")
        assert local_db_utils.is_store_unhydrated("api_keys") is True
        with pytest.raises(ValueError, match="deserialize"):
            local_db_utils.read_store("api_keys", None)
        assert local_db_utils._commit(api_keys={"k": {"id": "k"}}) is False

        local_db_utils.close_local_db()
        assert local_db_utils.is_store_unhydrated("api_keys") is False
    finally:
        local_db_utils._unhydrated_mongo_stores.clear()
        local_db_utils._state = prev_state
        local_db_utils._sqlite_closed = prev_closed
        st.close()


