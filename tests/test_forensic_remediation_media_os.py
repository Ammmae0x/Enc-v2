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
from unittest.mock import AsyncMock, patch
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
        assert local_db_utils._commit(webhooks={"wh_m": {"url": "https://example.com"}}) is True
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
    opts = ytdlp_worker._base_ydl_opts({"allow_private": True})
    assert "ffmpeg_location" not in opts

    ytdlp_worker._install_parent_deferred_merger()
    import yt_dlp

    v_file = tmp_path / "clip.f137.mp4"
    a_file = tmp_path / "clip.f140.m4a"
    v_file.write_bytes(b"video-bytes")
    a_file.write_bytes(b"audio-bytes")

    # Verify FFmpegMergerPP works for bestvideo*+bestaudio/best without spawning subprocesses
    with patch("subprocess.Popen", side_effect=AssertionError("subprocess forbidden")):
        with yt_dlp.YoutubeDL(
            {
                "quiet": True,
                "no_warnings": True,
                "format": "bestvideo*+bestaudio/best",
                "outtmpl": str(tmp_path / "%(id)s.%(ext)s"),
            }
        ) as ydl:
            ydl.deferred_merge_files = []
            pp = yt_dlp.YoutubeDL.FFmpegMergerPP(ydl)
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
            files_to_delete, returned = pp.run(info)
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
            enq = await client.post(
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
        r_401 = await client.post(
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
    work_dir = tmp_path / "worker_tmp"
    work_dir.mkdir()
    cleanup = asyncio.create_task(ytdlp_utils._shielded_cleanup_worker(proc, None, str(work_dir)))
    await asyncio.sleep(0)
    cleanup.cancel()
    try:
        await cleanup
    except asyncio.CancelledError:
        pass
    assert proc.returncode is not None
    assert not work_dir.exists()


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
        res = await client.post(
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
        r1 = await client.post(
            "/api/workflows/dry_run",
            headers={**AUTH, "Content-Type": "application/json"},
            json={"items": [deep]},
        )
        assert r1.status == 400

        r2 = await client.post(
            "/api/workflows/dry_run",
            headers={**AUTH, "Content-Type": "application/json"},
            json={"rules": [{"id": "bad rule with spaces", "condition": {}, "actions": []}]},
        )
        assert r2.status == 400

        # Invalid cooldown_sec rejected with 400; 0 and 86400 accepted
        with patch("bot.utils.local_db_utils._commit", return_value=True):
            alerts_hub.reset_memory()
            for bad_cd in (-1, 86401, True, "abc", 12.5):
                r_bad = await client.post(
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
                r_ok = await client.post(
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
            res = await client.post(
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
        "bot.utils.history_utils.dashboard_history_snapshot",
        lambda: {"records": []},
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
