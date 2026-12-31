"""Offline tests for the 7 Enc-v2 power bundle features and RBAC enforcement."""

from __future__ import annotations

import asyncio
import copy
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from PIL import Image, ImageDraw

from bot.config import _bot, conf
from bot.startup import after as after_mod
from bot.utils import (
    autosub_utils,
    frame_selection,
    host_telemetry,
    intel_settings,
    ytdlp_utils,
)
from bot.web import api, intake, ops, rbac
from bot.web.server import create_app
from bot.workers.downloaders import dl_helpers
from bot.workers.handlers import manage_lifecycle, queue_bulk, queue_enqueue
from bot.workers.uploaders import upload as upload_mod
from tests.dashboard_client import dashboard_post

SECRET = "power-bundle-master-secret"
AUTH = {"Authorization": f"Bearer {SECRET}"}


@pytest.fixture
def clean_state(monkeypatch):
    """Snapshot and restore global _bot queue, pause, and telemetry state."""
    prev_queue = copy.deepcopy(_bot.queue)
    prev_meta = copy.deepcopy(_bot.queue_meta)
    prev_bqueue = dict(_bot.batch_queue)
    prev_paused = list(_bot.paused)
    prev_draining = getattr(_bot, "draining", False)
    prev_pac = getattr(_bot, "pause_after_current", False)
    prev_ver = getattr(_bot, "queue_version", 0)
    prev_scope = getattr(_bot, "queue_dedup_scope", "both")
    prev_hist = copy.deepcopy(getattr(_bot, "encode_history", {}))
    prev_owner = conf.OWNER

    _bot.queue.clear()
    _bot.queue_meta.clear()
    _bot.batch_queue.clear()
    _bot.paused.clear()
    _bot.draining = False
    _bot.pause_after_current = False
    _bot.queue_version = 10
    _bot.queue_dedup_scope = "both"
    _bot.encode_history = {"seen_unique_ids": {}, "records": []}
    conf.OWNER = "123456"
    host_telemetry.clear_host_telemetry()
    dl_helpers.prefetch_manager.ready.clear()
    dl_helpers.prefetch_manager.in_flight.clear()
    dl_helpers.prefetch_manager.stage_paths.clear()
    dl_helpers.prefetch_manager.progress_by_qid.clear()
    dl_helpers._cache_target_qid = None
    dl_helpers._cache_task = None

    yield

    _bot.queue.clear()
    _bot.queue.update(prev_queue)
    _bot.queue_meta.clear()
    _bot.queue_meta.update(prev_meta)
    _bot.batch_queue.clear()
    _bot.batch_queue.update(prev_bqueue)
    _bot.paused[:] = prev_paused
    _bot.draining = prev_draining
    _bot.pause_after_current = prev_pac
    _bot.queue_version = prev_ver
    _bot.queue_dedup_scope = prev_scope
    _bot.encode_history = prev_hist
    conf.OWNER = prev_owner
    host_telemetry.clear_host_telemetry()
    dl_helpers.prefetch_manager.ready.clear()
    dl_helpers.prefetch_manager.in_flight.clear()
    dl_helpers.prefetch_manager.stage_paths.clear()
    dl_helpers.prefetch_manager.progress_by_qid.clear()
    dl_helpers._cache_target_qid = None
    dl_helpers._cache_task = None


def _entry(name: str, url: str, owner_id: int = 123456):
    return [name, (owner_id, None), ("-c:v libx265", "720", ("aria2", "None"), None, (True, url))]


# ---------------------------------------------------------------------------
# 1. [#2] Bulk Multi-URL Paste with Instant Pre-Dedup Summary
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_enqueue_bulk_dedup_ssrf_comments_and_force(clean_state, monkeypatch):
    existing_url = "https://cdn.example.org/ep01.mp4"
    hist_url = "https://cdn.example.org/already_done.mp4"
    _bot.queue[(123456, "q1")] = _entry("ep01.mp4", existing_url)
    _bot.queue_meta[(123456, "q1")] = {"file_unique_id": ytdlp_utils.dedup_url_key(existing_url)}
    _bot.encode_history = {
        "seen_unique_ids": {ytdlp_utils.dedup_url_key(hist_url): {"name": "done.mp4"}},
        "records": [],
    }

    probe_calls = []

    async def fake_validate(url, *, fail_closed_on_dns_error=True):
        if "127.0.0.1" in url or not url.startswith(("http://", "https://")):
            raise ops.APIError("Blocked non-public URL", 400)
        return url

    async def fake_detect(url, *, probe_network=True):
        probe_calls.append((url, probe_network))
        return {"yt": "watch" in url, "mode": "ytdlp" if "watch" in url else "direct", "quality": "best"}

    monkeypatch.setattr(intake, "resolve_and_validate_public_http_url", fake_validate)
    monkeypatch.setattr(intake, "detect_url_intake_mode", fake_detect)
    monkeypatch.setattr(intake.bot_utils, "get_v", lambda: "-c:v libx265")
    monkeypatch.setattr(intake.bot_utils, "get_f", lambda: "720")

    raw_text = "\n".join(
        [
            "",
            "# comment line",
            existing_url,
            hist_url,
            "https://cdn.example.org/new_one.mp4",
            "https://cdn.example.org/new_one.mp4",  # intra-batch dup
            "http://127.0.0.1/secret.mp4",  # SSRF
            "file:///etc/passwd",  # bad scheme
            "https://video.example.net/watch?v=abc",
        ]
    )
    res = await intake.enqueue_bulk_urls(
        {"urls": raw_text},
        identity_fn=lambda k: f"{k[0]}:{k[1]}",
        save_fn=AsyncMock(return_value=True),
    )
    assert res["ok"] is True
    assert res["total_submitted"] == 7
    assert res["enqueued"] == 2
    assert res["duplicates_skipped"] == 3  # queue + history + intra-batch
    assert res["invalid_count"] == 2
    assert len(res["errors"]) == 2
    assert all(probe is False for _, probe in probe_calls)

    # force=True bypasses dedup and marks force_dup=True
    res_force = await intake.enqueue_bulk_urls(
        {"urls": [existing_url], "force": True},
        identity_fn=lambda k: f"{k[0]}:{k[1]}",
        save_fn=AsyncMock(return_value=True),
    )
    assert res_force["enqueued"] == 1
    assert res_force["duplicates_skipped"] == 0
    new_qids = [q for q in _bot.queue if q != (123456, "q1")]
    assert any(_bot.queue_meta[q].get("force_dup") is True for q in new_qids)


@pytest.mark.asyncio
async def test_enqueue_bulk_mixed_inputs_dont_queue_collection_as_video(clean_state, monkeypatch):
    direct = "https://cdn.example.org/lecture.mp4"
    single = "https://video.example.org/watch/lecture"
    collection = "https://video.example.org/playlist/course"
    unknown = "https://cdn.example.org/opaque-link"
    bad = "http://127.0.0.1/private.mp4"

    async def validate(url, *, fail_closed_on_dns_error=True):
        assert fail_closed_on_dns_error
        if url == bad:
            raise ops.APIError("Blocked non-public URL", 400)
        return url

    async def detect(url, *, probe_network=True):
        assert probe_network is False
        return {
            direct: {"mode": "direct", "yt": False, "reason": "direct_ext"},
            single: {"mode": "ytdlp", "yt": True, "quality": "best"},
            collection: {"mode": "collection", "yt": True, "quality": "best"},
            unknown: {"mode": "direct", "yt": False, "reason": "default_direct"},
        }[url]

    monkeypatch.setattr(intake, "resolve_and_validate_public_http_url", validate)
    monkeypatch.setattr(intake, "detect_url_intake_mode", detect)
    monkeypatch.setattr(intake.bot_utils, "get_v", lambda: "-c:v libx265")
    monkeypatch.setattr(intake.bot_utils, "get_f", lambda: "720")
    extract = AsyncMock(side_effect=AssertionError("Bulk must not extract collections"))
    monkeypatch.setattr(ytdlp_utils, "extract_collection", extract)
    save = AsyncMock(return_value=True)
    result = await intake.enqueue_bulk_urls(
        {"urls": [direct, "# comment", collection, single, unknown, bad, direct], "limit": "all"},
        identity_fn=str,
        save_fn=save,
    )
    assert result["total_submitted"] == 6
    assert result["enqueued"] == 2
    assert result["duplicates_skipped"] == 1
    assert result["invalid_count"] == 1
    assert result["review_count"] == 2
    assert [(r["index"], r["mode"]) for r in result["review"]] == [(1, "collection"), (3, "unknown")]
    assert result["errors"][0]["index"] == 4
    assert [item[2][4][1] for item in _bot.queue.values()] == [direct, single]
    assert [item[2][2][0] for item in _bot.queue.values()] == ["aria2", "yt-dlp"]
    assert all("yt_limit" not in meta for meta in _bot.queue_meta.values())
    extract.assert_not_awaited()
    save.assert_awaited_once()

    result = await intake.enqueue_bulk_urls(
        {"urls": [collection, unknown], "force": True},
        identity_fn=str,
        save_fn=save,
    )
    assert result["enqueued"] == 0
    assert result["review_count"] == 2
    assert len(_bot.queue) == 2
    save.assert_awaited_once()

    result = await intake.enqueue_bulk_urls(
        {"urls": [bad]},
        identity_fn=str,
        save_fn=save,
    )
    assert result["enqueued"] == 0
    assert result["invalid_count"] == 1
    assert result["review_count"] == 0
    assert result["revision"] == _bot.queue_version
    save.assert_awaited_once()


@pytest.mark.asyncio
async def test_enqueue_bulk_enforces_100_url_cap(clean_state):
    urls = [f"https://cdn.example.org/v{i}.mp4" for i in range(101)]
    with pytest.raises(ops.APIError) as exc:
        await intake.enqueue_bulk_urls(
            {"urls": urls},
            identity_fn=lambda k: str(k),
            save_fn=AsyncMock(return_value=True),
        )
    assert exc.value.status == 400


# ---------------------------------------------------------------------------
# 2. [#5] Dashboard Queue Maintenance Tools: Sort, Dedup, Bulk Filter-Delete
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_queue_sort_by_metrics_and_revision_conflict(clean_state, monkeypatch):
    monkeypatch.setattr("bot.utils.queue_query.save_queue_undo_snapshot", lambda *a, **k: None)
    monkeypatch.setattr("bot.workers.handlers.queue.save2db", AsyncMock(return_value=True))
    monkeypatch.setattr("bot.workers.handlers.queue.save2db_queue_and_batches", AsyncMock(return_value=True))

    _bot.queue[(1, "active")] = _entry("Active.mkv", "https://a.example/0.mp4")
    _bot.queue[(1, "b")] = _entry("Show - S01E02.mkv", "https://a.example/2.mp4")
    _bot.queue[(1, "a")] = _entry("Show - S01E01.mkv", "https://a.example/1.mp4")
    _bot.queue[(1, "missing")] = _entry("NoSize.mkv", "https://a.example/x.mp4")
    _bot.queue_meta[(1, "b")] = {"size_bytes": 500_000, "media_seconds": 100.0}
    _bot.queue_meta[(1, "a")] = {"size_bytes": 100_000, "media_seconds": 600.0}
    _bot.queue_meta[(1, "missing")] = {}

    # Missing revision -> 409
    with pytest.raises(web.HTTPConflict):
        await api.queue_action("sort", {"by": "size", "order": "asc"})

    # Sort by size asc (missing tail, slot 0 pinned)
    res = await api.queue_action("sort", {"by": "size", "order": "asc", "revision": _bot.queue_version})
    assert res["ok"] is True
    assert list(_bot.queue.keys()) == [(1, "active"), (1, "a"), (1, "b"), (1, "missing")]

    # Sort by duration desc (missing tail, slot 0 pinned)
    await api.queue_action("sort", {"by": "dur", "order": "desc", "revision": _bot.queue_version})
    assert list(_bot.queue.keys()) == [(1, "active"), (1, "a"), (1, "b"), (1, "missing")]

    # Sort by name desc
    await api.queue_action("sort", {"by": "name", "order": "desc", "revision": _bot.queue_version})
    assert list(_bot.queue.keys())[0] == (1, "active")
    assert list(_bot.queue.keys())[1] == (1, "b")

    # Sort by series asc
    await api.queue_action("sort", {"by": "series", "order": "asc", "revision": _bot.queue_version})
    assert list(_bot.queue.keys())[0] == (1, "active")
    assert (1, "a") in list(_bot.queue.keys())[1:3]


@pytest.mark.asyncio
async def test_dedup_queue_now_respects_scope_force_dup_and_protected(clean_state, monkeypatch):
    url_dup = "https://cdn.example.org/dup.mp4"
    url_hist = "https://cdn.example.org/hist.mp4"
    uid_dup = ytdlp_utils.dedup_url_key(url_dup)
    uid_hist = ytdlp_utils.dedup_url_key(url_hist)

    _bot.queue[(1, "active")] = _entry("active.mp4", url_dup)
    _bot.queue[(1, "dup_rm")] = _entry("dup_rm.mp4", url_dup)
    _bot.queue[(1, "dup_force")] = _entry("dup_force.mp4", url_dup)
    _bot.queue[(1, "hist_item")] = _entry("hist.mp4", url_hist)
    _bot.queue_meta[(1, "active")] = {"file_unique_id": uid_dup}
    _bot.queue_meta[(1, "dup_rm")] = {"file_unique_id": uid_dup}
    _bot.queue_meta[(1, "dup_force")] = {"file_unique_id": uid_dup, "force_dup": True}
    _bot.queue_meta[(1, "hist_item")] = {"file_unique_id": uid_hist}
    _bot.encode_history = {"seen_unique_ids": {uid_hist: {"name": "hist.mp4"}}, "records": []}

    monkeypatch.setattr("bot.workers.handlers.queue._cleanup_cleared_job_state", lambda keys: None)
    monkeypatch.setattr("bot.workers.handlers.queue.sync_active_queue_uids", lambda: None)

    # queue_only removes dup_rm, preserves active, force_dup, and hist_item
    _bot.queue_dedup_scope = "queue_only"
    res1 = await ops.dedup_queue_now(save_fn=AsyncMock(return_value=True))
    assert res1["removed"] == 1
    assert set(_bot.queue) == {(1, "active"), (1, "dup_force"), (1, "hist_item")}

    # history_only removes hist_item
    _bot.queue_dedup_scope = "history_only"
    res2 = await ops.dedup_queue_now(save_fn=AsyncMock(return_value=True))
    assert res2["removed"] == 1
    assert set(_bot.queue) == {(1, "active"), (1, "dup_force")}


@pytest.mark.asyncio
async def test_bulk_remove_dry_run_apply_and_rollback(clean_state, monkeypatch):
    _bot.queue[(1, "active")] = _entry("alpha_active.mp4", "https://bad.example.com/0.mp4")
    _bot.queue[(1, "m1")] = _entry("alpha_big.mp4", "https://sub.bad.example.com/1.mp4")
    _bot.queue[(1, "m2")] = _entry("beta_small.mp4", "https://good.example.org/2.mp4")
    _bot.queue_meta[(1, "active")] = {"size_bytes": 500 * 1048576}
    _bot.queue_meta[(1, "m1")] = {"size_bytes": 400 * 1048576}
    _bot.queue_meta[(1, "m2")] = {"size_bytes": 50 * 1048576}

    monkeypatch.setattr("bot.workers.handlers.queue._cleanup_cleared_job_state", lambda keys: None)
    monkeypatch.setattr("bot.workers.handlers.queue.sync_active_queue_uids", lambda: None)

    # Dry-run never mutates queue and excludes protected slot 0
    preview = await ops.bulk_remove_queue(
        {"dry_run": True, "host": "bad.example.com", "min_size_mb": 100}
    )
    assert preview["matched_count"] == 1
    assert preview["sample_names"] == ["alpha_big.mp4"]
    assert set(_bot.queue) == {(1, "active"), (1, "m1"), (1, "m2")}

    # Persist failure rolls back cleanly
    with pytest.raises(web.HTTPServiceUnavailable):
        await ops.bulk_remove_queue(
            {"dry_run": False, "preview_token": preview["preview_token"], "revision": preview["revision"], "host": "bad.example.com", "min_size_mb": 100},
            save_fn=AsyncMock(return_value=False),
        )
    assert set(_bot.queue) == {(1, "active"), (1, "m1"), (1, "m2")}

    # Successful delete removes only matching idle item and reconciles prefetch
    with patch.object(dl_helpers, "reconcile_prefetch_with_queue") as rec_mock:
        preview = await ops.bulk_remove_queue({"dry_run": True, "contains": "alpha"})
        res = await ops.bulk_remove_queue(
            {"dry_run": False, "contains": "alpha", "revision": preview["revision"], "preview_token": preview["preview_token"]},
            save_fn=AsyncMock(return_value=True),
        )
    assert res["removed"] == 1
    assert set(_bot.queue) == {(1, "active"), (1, "m2")}
    rec_mock.assert_called_once()


# ---------------------------------------------------------------------------
# 3. [#20] One-Click "Pause After Current Job"
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_pause_after_current_lifecycle_and_owner_cmd(clean_state, monkeypatch):
    _bot.queue[(1, "active")] = _entry("active.mkv", "https://example.com/a.mp4")
    _bot.queue[(1, "next")] = _entry("next.mkv", "https://example.com/b.mp4")

    # API toggle arms flag & reconciles prefetch
    with patch("bot.workers.downloaders.dl_helpers.reconcile_prefetch_with_queue") as rec:
        res = await ops.pause_after_current_action({"enabled": True})
    assert res["pause_after_current"] is True
    assert _bot.pause_after_current is True
    rec.assert_called_once()

    # Exposed in /api/overview and /api/queue
    monkeypatch.setattr(api, "load_presets", lambda: {})
    assert api.overview()["pause_after_current"] is True
    q_snap = await api.snapshot("/api/queue", {})
    assert q_snap["pause_after_current"] is True

    # Non-owner denied /pauseafter
    non_owner_ev = SimpleNamespace(sender_id=999999, reply=AsyncMock())
    monkeypatch.setattr("bot.workers.handlers.manage.try_delete", AsyncMock())
    await manage_lifecycle.pauseafter(non_owner_ev, "off")
    assert _bot.pause_after_current is True

    # Owner status/off/on
    owner_ev = SimpleNamespace(sender_id=123456, reply=AsyncMock())
    await manage_lifecycle.pauseafter(owner_ev, "status")
    assert "armed" in owner_ev.reply.call_args.args[0].lower()
    await manage_lifecycle.pauseafter(owner_ev, "off")
    assert _bot.pause_after_current is False
    await manage_lifecycle.pauseafter(owner_ev, "on")
    assert _bot.pause_after_current is True

    # When current job completes, maybe_complete_pause_after_current pauses queue and clears flag
    triggered = await after_mod.maybe_complete_pause_after_current()
    assert triggered is True
    assert _bot.pause_after_current is False
    assert 0 in _bot.paused

    # Resume clears pause_after_current
    _bot.pause_after_current = True
    await api.queue_action("resume", {})
    assert _bot.pause_after_current is False
    assert 0 not in _bot.paused


# ---------------------------------------------------------------------------
# 4. [#8] Queue-Reorder & Edit-Aware Smart Prefetch
# ---------------------------------------------------------------------------


def test_reconcile_prefetch_delete_pause_ram_and_reorder(tmp_path, monkeypatch):
    pm = dl_helpers.prefetch_manager
    pm.ready.clear()
    pm.in_flight.clear()
    pm.stage_paths.clear()
    pm.progress_by_qid.clear()
    dl_helpers._cache_target_qid = None
    _bot.paused.clear()
    _bot.draining = False
    _bot.pause_after_current = False

    monkeypatch.setattr(conf, "CACHE_DL", True, raising=False)
    monkeypatch.setattr(conf, "CACHE_DL_MAX_ITEMS", 2, raising=False)
    monkeypatch.setattr(pm, "has_disk_budget", lambda *_a, **_k: True)
    monkeypatch.setattr("bot.utils.telemetry.read_container_memory", lambda: {"pct": 25.0})

    deleted_file = tmp_path / "deleted.ready"
    deleted_file.write_bytes(b"abc")
    kept_file = tmp_path / "kept.ready"
    kept_file.write_bytes(b"xyz")

    pm.ready[(1, "gone")] = {"ready_path": str(deleted_file), "size_bytes": 3}
    pm.ready[(1, "kept")] = {"ready_path": str(kept_file), "size_bytes": 3}
    pm.in_flight[(1, "stale")] = SimpleNamespace(done=lambda: False)
    pm.record_progress((1, "stale"), 40, 100)  # 40% <= 85%

    cancelled_calls = []

    def fake_cancel(*, target_qid=None, preserve_ready=True, **_k):
        cancelled_calls.append((target_qid, preserve_ready))
        pm.in_flight.pop(target_qid, None)
        return True

    monkeypatch.setattr(dl_helpers, "cancel_prefetch", fake_cancel)

    q = {
        (1, "active"): _entry("active.mkv", "https://a/0.mp4"),
        (1, "new_next"): _entry("next.mkv", "https://a/1.mp4"),
        (1, "kept"): _entry("kept.mkv", "https://a/2.mp4"),
        (1, "stale"): _entry("stale.mkv", "https://a/3.mp4"),
    }
    res = pm.reconcile_prefetch_with_queue(q, active_qid=(1, "active"))
    assert (1, "gone") in res["evicted"]
    assert not deleted_file.exists()
    assert kept_file.exists()
    assert (1, "stale") in res["cancelled"]
    assert res["scheduled"] == (1, "new_next")

    # Nearly done (>85%) within cap is NOT cancelled
    pm.in_flight[(1, "almost")] = SimpleNamespace(done=lambda: False)
    pm.record_progress((1, "almost"), 90, 100)
    q2 = {
        (1, "active"): _entry("active.mkv", "https://a/0.mp4"),
        (1, "new_next"): _entry("next.mkv", "https://a/1.mp4"),
        (1, "almost"): _entry("almost.mkv", "https://a/4.mp4"),
    }
    res2 = pm.reconcile_prefetch_with_queue(q2, active_qid=(1, "active"))
    assert (1, "almost") not in res2["cancelled"]

    # High RAM (>= unified prefetch_max_ram_pct, default 80% / 70% on <=1 GiB) suppresses and cancels non-active in-flight
    monkeypatch.setattr("bot.utils.telemetry.read_container_memory", lambda: {"pct": 85.0})
    res3 = pm.reconcile_prefetch_with_queue(q2, active_qid=(1, "active"))
    assert res3["suppressed"] is not None
    assert (1, "almost") in res3["cancelled"]
    assert res3["scheduled"] is None


# ---------------------------------------------------------------------------
# 5. [#7] Per-Host Speed & Health Telemetry Panel
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_host_telemetry_bounded_redacted_and_ops_api(clean_state):
    assert host_telemetry.MAX_EVENTS == 200
    assert host_telemetry.normalize_host("https://user:secret@CDN.Example.COM:8443/path?tok=123#frag") == "cdn.example.com"

    # Push 250 events to verify ring buffer bound at 200
    for i in range(250):
        host_telemetry.record_download_event(
            f"https://user:pw@slow.example.org/file_{i}?token=secret",
            ok=(i % 2 == 0),
            speed_mbs=2.0 if i % 2 == 0 else 0.0,
            mode="aria2",
            error_category="https://leak.invalid/?secret=1" if i % 5 == 0 else "timeout",
        )
    host_telemetry.record_download_event("https://fast.example.com/a.mp4", ok=True, speed_mbs=12.5, mode="ytdlp")
    host_telemetry.record_download_event("https://fast.example.com/b.mp4", ok=True, speed_mbs=7.5, mode="ytdlp")

    snap = host_telemetry.get_host_health_snapshot()
    assert snap["event_count"] == 200
    assert snap["hosts"][0]["host"] == "slow.example.org"
    raw_dump = json.dumps(snap)
    assert "secret" not in raw_dump
    assert "token=" not in raw_dump
    assert "leak.invalid" not in raw_dump

    fast = next(h for h in snap["hosts"] if h["host"] == "fast.example.com")
    assert fast["attempts"] == 2
    assert fast["success_rate_pct"] == 100.0
    assert fast["avg_speed_mbs"] == 10.0
    assert fast["max_speed_mbs"] == 12.5
    assert fast["last_mode"] == "ytdlp"

    api_snap = await api.snapshot("/api/ops/host_health", {})
    assert api_snap == snap
    full_ops = ops.ops_snapshot()
    assert full_ops["host_health"] == snap


# ---------------------------------------------------------------------------
# 6. [#3] Opt-In Offline STT Auto-Sub Pipeline
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_autosub_defaults_flags_skip_and_mux_args(tmp_path, monkeypatch):
    assert intel_settings.DEFAULTS["studio_auto_sub_mode"] == "off"
    assert autosub_utils.resolve_effective_auto_sub_mode({"studio_auto_sub_mode": "off"}, None) == "off"

    rem, mode, err = queue_enqueue._extract_autosub_flag("--autosub https://example.com/v.mp4")
    assert err is None and mode == "soft" and "https://example.com/v.mp4" in rem
    rem2, mode2, err2 = queue_enqueue._extract_autosub_flag("--autosub-hard https://example.com/v.mp4")
    assert err2 is None and mode2 == "hard" and "https://example.com/v.mp4" in rem2
    _, _, err3 = queue_enqueue._extract_autosub_flag("--autosub=invalid")
    assert err3 is not None
    raw_unrelated = "-n 'My Episode (1080p)' https://example.com/v.mp4"
    rem_fast, mode_fast, err_fast = queue_enqueue._extract_autosub_flag(raw_unrelated)
    assert err_fast is None and mode_fast is None and rem_fast == raw_unrelated

    # No audio stream skips cleanly
    vid = tmp_path / "silent.mp4"
    vid.write_bytes(b"fake")
    assert await autosub_utils.generate_auto_sub_srt(str(vid), profile={"audio_streams": []}) == (None, None)

    # Preflight failure skips gracefully and leaves no temp dir behind
    monkeypatch.setenv("AUTOSUB_MODEL", str(tmp_path / "model.bin"))
    monkeypatch.setenv("AUTOSUB_BACKEND", "faster-whisper")
    cfg = autosub_utils.resolve_stt_config()
    for preflight in (True, False):
        argv = autosub_utils._build_transcribe_argv(str(vid), str(tmp_path), cfg, preflight=preflight)
        assert argv[argv.index("--profile") + 1] == "accurate"
        assert ("--preflight" in argv) is preflight
    with patch.object(autosub_utils, "run_subprocess_exec", AsyncMock(return_value=(1, "", "low ram"))):
        srt, cleanup_dir = await autosub_utils.generate_auto_sub_srt(
            str(vid), profile={"audio_streams": [{"codec_name": "aac"}]}
        )
    assert srt is None and cleanup_dir is None

    # Soft-sub mux args for MKV and MP4
    base_mkv = ["ffmpeg", "-i", "in.mkv", "-c:v", "libx265", "out.mkv"]
    mux_mkv = autosub_utils.build_softsub_mux_args(
        base_mkv, "/tmp/a.srt", "out.mkv", src_profile={"subtitle_streams": []}
    )
    assert "-c:s:0" in mux_mkv and "srt" in mux_mkv
    assert "language=eng" in mux_mkv and "title=Auto-Sub (EN)" in mux_mkv
    assert "-metadata:s:s:0" in mux_mkv

    base_mp4 = ["ffmpeg", "-i", "in.mp4", "-map", "0:v:0", "-map", "0:s:0", "out.mp4"]
    mux_mp4 = autosub_utils.build_softsub_mux_args(base_mp4, "/tmp/a.srt", "out.mp4")
    assert "mov_text" in mux_mp4 and "-metadata:s:s:1" in mux_mp4

    # Hard-sub delegates to sub_utils.build_text_sub_filter
    filt = autosub_utils.build_hardsub_burn_filter("/tmp/my:sub's.srt")
    assert filt.startswith("subtitles=")


# ---------------------------------------------------------------------------
# 7. [#16] Smart Auto-Thumbnail Selector
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_smart_thumbnail_picks_sharp_frame_and_preserves_custom(tmp_path, monkeypatch):
    assert intel_settings.DEFAULTS["smart_auto_thumb_enabled"] is True

    # Missing file returns None cleanly
    assert await frame_selection.select_smart_thumbnail(str(tmp_path / "missing.mp4"), str(tmp_path / "o.jpg")) is None

    # Synthetic black, white, blurry gray, and sharp checkerboard frames
    black = tmp_path / "c0.png"
    white = tmp_path / "c1.png"
    gray = tmp_path / "c2.png"
    sharp = tmp_path / "c3.png"
    with Image.new("RGB", (640, 360), (5, 5, 5)) as im:
        im.save(black)
    with Image.new("RGB", (640, 360), (250, 250, 250)) as im:
        im.save(white)
    with Image.new("RGB", (640, 360), (128, 128, 128)) as im:
        im.save(gray)
    with Image.new("RGB", (640, 360), (40, 40, 40)) as im:
        draw = ImageDraw.Draw(im)
        for x in range(0, 640, 32):
            for y in range(0, 360, 32):
                if ((x // 32) + (y // 32)) % 2 == 0:
                    draw.rectangle([x, y, x + 31, y + 31], fill=(220, 220, 220))
        im.save(sharp)

    out_thumb = tmp_path / "winner.jpg"
    picked = frame_selection._pick_and_save_best_frame(
        [str(black), str(white), str(gray), str(sharp)], str(out_thumb)
    )
    assert picked == str(out_thumb)
    assert out_thumb.is_file()
    assert out_thumb.stat().st_size < 200 * 1024
    with Image.open(out_thumb) as res_im:
        assert max(res_im.size) <= 320

    # Custom per-job thumbnail is preserved without invoking smart selector
    custom_thumb = tmp_path / "custom.jpg"
    custom_thumb.write_bytes(b"custom")
    with patch.object(frame_selection, "select_smart_thumbnail", AsyncMock()) as smart_mock:
        resolved = await upload_mod._resolve_upload_thumb(
            str(tmp_path / "vid.mkv"), str(custom_thumb), str(tmp_path / "gen.jpg"), duration=120
        )
    assert resolved == str(custom_thumb)
    smart_mock.assert_not_called()

    # Custom global thumb.jpg is preserved when not marked deleted
    global_thumb = tmp_path / "thumb.jpg"
    global_thumb.write_bytes(b"global")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("bot.utils.local_db_utils.is_local_thumb_deleted", lambda: False)
    with patch.object(frame_selection, "select_smart_thumbnail", AsyncMock()) as smart_mock:
        resolved_global = await upload_mod._resolve_upload_thumb(
            str(tmp_path / "vid.mkv"), str(global_thumb), str(tmp_path / "gen.jpg"), duration=120
        )
    assert resolved_global == str(global_thumb)
    smart_mock.assert_not_called()

    # When smart selector returns None, _resolve_upload_thumb falls back to prepare_thumbnail
    vid = tmp_path / "vid.mkv"
    vid.write_bytes(b"fake")
    fallback = str(tmp_path / "gen.jpg")
    with patch.object(frame_selection, "select_smart_thumbnail", AsyncMock(return_value=None)), patch.object(
        upload_mod, "prepare_thumbnail", AsyncMock(return_value=fallback)
    ) as prep_mock:
        resolved_fb = await upload_mod._resolve_upload_thumb(str(vid), None, fallback, duration=120)
    assert resolved_fb == fallback
    prep_mock.assert_awaited_once()


# ---------------------------------------------------------------------------
# 8. RBAC Fail-Closed Enforcement for All New Routes
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_rbac_new_routes_fail_closed(clean_state, monkeypatch):
    assert rbac.required_permission("POST", "/api/queue/enqueue_bulk") == "enqueue"
    assert rbac.required_permission("POST", "/api/queue/dedup") == "queue_write"
    assert rbac.required_permission("POST", "/api/queue/bulk_remove") == "queue_write"
    assert rbac.required_permission("POST", "/api/queue/pause_after_current") == "encode_control"
    assert rbac.required_permission("GET", "/api/ops/host_health") == "read"
    assert rbac.required_permission("POST", "/api/ops/host_health") != "read"

    rbac.reset_memory()
    monkeypatch.setattr(_bot, "rbac_enabled", True, raising=False)
    with patch("bot.utils.local_db_utils._commit", return_value=True):
        viewer = rbac.create_key("v", role="viewer", ttl_days=1)
        ingest = rbac.create_key("i", role="ingest", ttl_days=1)
        operator = rbac.create_key("o", role="operator", ttl_days=1)

        async with TestClient(TestServer(create_app(SECRET))) as client:
            # Unauthenticated -> 401
            assert (await client.get("/api/ops/host_health")).status == 401
            assert (await dashboard_post(client, "/api/queue/dedup", json={})).status == 401

            # Viewer: can read host_health, denied all writes
            assert (
                await client.get("/api/ops/host_health", headers={"Authorization": f"Bearer {viewer['token']}"})
            ).status == 200
            for path, payload in (
                ("/api/queue/enqueue_bulk", {"urls": ""}),
                ("/api/queue/dedup", {}),
                ("/api/queue/bulk_remove", {"dry_run": True, "contains": "x"}),
                ("/api/queue/pause_after_current", {"enabled": True}),
            ):
                r = await dashboard_post(client,
                    path,
                    headers={"Authorization": f"Bearer {viewer['token']}"},
                    json=payload,
                )
                assert r.status == 403, f"viewer should be denied {path}"

            # Ingest: allowed enqueue_bulk, denied queue_write / encode_control
            assert (
                await dashboard_post(client,
                    "/api/queue/enqueue_bulk",
                    headers={"Authorization": f"Bearer {ingest['token']}"},
                    json={"urls": ""},
                )
            ).status == 200
            assert (
                await dashboard_post(client,
                    "/api/queue/dedup",
                    headers={"Authorization": f"Bearer {ingest['token']}"},
                    json={},
                )
            ).status == 403
            assert (
                await dashboard_post(client,
                    "/api/queue/pause_after_current",
                    headers={"Authorization": f"Bearer {ingest['token']}"},
                    json={"enabled": True},
                )
            ).status == 403

            # Operator: allowed queue_write & encode_control
            assert (
                await dashboard_post(client,
                    "/api/queue/dedup",
                    headers={"Authorization": f"Bearer {operator['token']}"},
                    json={},
                )
            ).status == 200
            assert (
                await dashboard_post(client,
                    "/api/queue/pause_after_current",
                    headers={"Authorization": f"Bearer {operator['token']}"},
                    json={"enabled": True},
                )
            ).status == 200
    rbac.reset_memory()


@pytest.mark.parametrize("change", ["pause", "swap", "expire", "missing", "replay", "filter"])
async def test_removal_review_membership(clean_state, monkeypatch, change):
    for i in range(2):
        _bot.queue[(1, i)] = _entry("alpha.mp4", f"https://example.org/{i}")
    args = {"contains": "alpha"}
    preview = await ops.bulk_remove_queue(dict(args, dry_run=True))
    assert preview["matched_count"] == 1
    args.update(dry_run=False, revision=preview["revision"], preview_token=preview.get("preview_token"))
    save = AsyncMock(return_value=True)
    if change == "pause":
        _bot.paused.append(1)
    elif change == "swap":
        _bot.queue[(1, 2)] = _bot.queue.pop((1, 1))
    elif change == "expire":
        monkeypatch.setattr(ops, "_preview_clock", lambda: float("inf"), raising=False)
    elif change == "missing":
        args.pop("preview_token")
    elif change == "filter":
        args["contains"] = "alp"
    else:
        assert (await ops.bulk_remove_queue(args, save_fn=save))["removed"] == 1
        save.reset_mock()
    before = _bot.queue.copy()
    with pytest.raises(web.HTTPConflict):
        await ops.bulk_remove_queue(args, save_fn=save)
    assert _bot.queue == before
    save.assert_not_called()
