import asyncio
import os
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp.test_utils import TestClient, TestServer

from bot.config import _bot
from bot.utils import analytics_utils, db_utils, disk_governor, drain_state, queue_utils
from bot.utils.host_circuit_breaker import HostCircuitBreaker
from bot.web import health
from bot.web.rbac import required_permission, role_allows
from bot.web.server import create_app
from bot.workers.auto import transcode_retry
from bot.workers.downloaders import dl_helpers
from bot.workers.downloaders.dl_prefetch import PrefetchManager


@pytest.mark.parametrize(("reason", "kind", "category", "scope"), [
    ("Connection reset by peer", "DOWNLOAD", "transient_network", "host:cdn.example"),
    ("HTTP 429 Too Many Requests", "DOWNLOAD", "cdn_rate_limit", "host:cdn.example"),
    ("HTTP 410 Gone", "DOWNLOAD", "permanent_source_gone", None),
    ("HTTP 404 from https://cdn.example/video?token=hidden", "DOWNLOAD", "permanent_source_gone", None),
    ("Invalid data found when processing input", "DECODER_ERROR", "permanent_source_gone", None),
    ("HTTP 403 Forbidden", "DOWNLOAD", "auth_or_policy", None),
    ("Insufficient disk space", "DOWNLOAD", "disk_pressure", "job"),
    ("Unknown encoder x", "ENCODER_ERROR", "ffmpeg_stream_compat", None),
    ("Subtitle codec unsupported by muxer", "MUX_ERROR", "subtitle_mux_error", None),
])
def test_failure_playbooks_and_download_routes(reason, kind, category, scope):
    result = transcode_retry.failure_playbook({"reason": reason, "err_type": kind})
    assert result["recovery_category"] == category
    assert result["recovery_action"] == transcode_retry.RECOVERY_ACTIONS[category]
    assert "token" not in result["recovery_action"]
    assert transcode_retry.download_retry_scope(reason, 2, "cdn.example") == scope


def test_host_circuit_cooldown_observation_does_not_claim_probe():
    now = [10]
    registry = HostCircuitBreaker(clock=lambda: now[0])
    registry.record("cdn.example", "429", retry_after=90)
    assert registry.cooldown("cdn.example") == 90
    now[0] += 90
    assert registry.cooldown("cdn.example") == 0
    assert registry.admit("cdn.example")
    assert not registry.admit("cdn.example")


async def test_pressure_evicts_only_unowned_entries(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    manager = PrefetchManager()
    monkeypatch.setattr(dl_helpers, "prefetch_manager", manager)
    monkeypatch.setattr(queue_utils, "get_protected_runtime_paths", lambda: {str(tmp_path / "temp/active")})
    stale = time.time() - 2 * 86400

    def old_file(path):
        file = Path(path)
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(b"media")
        os.utime(file, (stale, stale))
        return file

    ready = old_file("downloads/.prefetch/ready.ready")
    foreground = old_file("downloads/.prefetch/foreground.ready")
    promoting = old_file("downloads/.prefetch/promoting.ready")
    in_flight = old_file("downloads/.prefetch/in-flight.part")
    orphan = old_file("downloads/.prefetch/orphan.part")
    active = old_file("temp/active")
    obsolete = old_file("temp/obsolete")
    recent = Path("temp/recent")
    recent.write_bytes(b"new temp")
    for qid, file in enumerate((ready, foreground, promoting)):
        manager.register_ready(qid, str(file), f"downloads/{qid}.mkv", 5)
        manager.ready[qid]["completed_at"] = stale
    manager._promoting[2] = object()
    manager.in_flight[3] = asyncio.get_running_loop().create_future()
    manager.stage_paths[3] = str(in_flight)
    # An untracked link cannot be followed, even if the target is stale.
    symlink = Path("downloads/.prefetch/alias.part")
    symlink.symlink_to(active.resolve())

    def status(**kwargs):
        freed = not ready.exists() and not orphan.exists() and not obsolete.exists()
        return {"ok": freed, "free_gb": 5 if freed else 0}

    try:
        assert (await disk_governor.reclaim_if_low(".", 2, active_qid=1, status_fn=status))["ok"]
    finally:
        manager.in_flight[3].cancel()
    assert not any(file.exists() for file in (ready, orphan, obsolete))
    assert all(file.read_bytes() == b"media" for file in (active, foreground, promoting, in_flight))
    assert recent.exists() and symlink.is_symlink()


async def test_healthy_disk_does_not_run_cleanup(monkeypatch):
    def status(**kwargs):
        return {"ok": True, "free_gb": 4}

    def invalid():
        pytest.fail("Pressure cleanup ran above the admission threshold")

    monkeypatch.setattr(dl_helpers.prefetch_manager, "evict_expired", invalid)
    assert (await disk_governor.reclaim_if_low(".", 2, status_fn=status))["ok"]


async def test_readiness_and_drain_transitions(monkeypatch):
    from bot.startup import after
    from bot.workers.auto import job_control, transcode

    monkeypatch.setattr(_bot, "paused", [0])
    monkeypatch.setattr(_bot, "draining", False)
    monkeypatch.setattr(_bot, "drain_owner", None)
    monkeypatch.setattr(_bot, "shutting_down", False)
    monkeypatch.setattr(_bot, "abtest_active", False, raising=False)
    monkeypatch.setattr(queue_utils, "is_any_stage_active", lambda: False)
    monkeypatch.setattr(dl_helpers, "_cache_task", None)
    monkeypatch.setattr(health, "probe_dependencies", lambda: {"sqlite": True, "mongo": None, "disk": True})
    monkeypatch.setattr(db_utils, "flush_mongo_mirrors", AsyncMock(return_value=True))
    monkeypatch.setattr(db_utils, "reconcile_queue_writes", AsyncMock())
    monkeypatch.setattr(db_utils, "queue_write_pending", lambda: False)
    monkeypatch.setattr(job_control, "active", SimpleNamespace())
    monkeypatch.setattr(after.tele, "send_message", AsyncMock())
    assert required_permission("POST", "/api/ops/drain") == "owner"
    assert not role_allows("operator", "owner")

    async with TestClient(TestServer(create_app("secret"))) as client:
        assert (await client.get("/healthz")).status == 200
        assert (await client.get("/readyz")).status == 200
        assert drain_state.set_drain(True, owner=123) == "draining"
        assert transcode.get_next_processable_job({("some", 1): object()}) == (None, None)
        assert not await after.finish_drain()
        response = await client.get("/readyz")
        assert response.status == 503 and (await response.json())["drain"] == "draining"
        monkeypatch.setattr(job_control, "active", None)
        db_utils.flush_mongo_mirrors.return_value = False
        assert not await after.finish_drain()
        db_utils.flush_mongo_mirrors.return_value = True
        assert await after.finish_drain()
        assert drain_state.drain_status() == "drained"
        assert (await client.get("/readyz")).status == 503
        assert (await client.get("/healthz")).status == 200
        after.tele.send_message.assert_awaited_once()
        assert drain_state.set_drain(False) == "running"
        assert _bot.paused == [0]
        for failed in ("sqlite", "mongo", "disk"):
            checks = {"sqlite": True, "mongo": True, "disk": True, failed: False}
            monkeypatch.setattr(health, "probe_dependencies", lambda checks=checks: checks)
            response = await client.get("/readyz")
            assert response.status == 503
            assert (await response.json())[failed] is False


def test_analytics_rollup_uses_daily_totals_and_detail_without_double_counting():
    now = datetime(2026, 4, 18, 12, tzinfo=UTC)
    gib = 1 << 30
    history = {
        "records": [
            {"timestamp": now.timestamp(), "input_bytes": 2 * gib, "output_bytes": gib,
             "codec": "hevc", "preset": "mobile", "source_host": "https://cdn.example/x?secret=1"},
            {"timestamp": (now - timedelta(days=15)).timestamp(), "input_bytes": 4 * gib,
             "output_bytes": gib, "codec": "av1", "preset": "archive"},
        ],
        "daily_history": {"2026-04-18": {"jobs": 4, "input_bytes": 10 * gib, "output_bytes": 4 * gib}},
    }
    failure = {"timestamp": now.timestamp(), "err_type": "DOWNLOAD", "reason": "HTTP 429"}
    recent = analytics_utils.operations_analytics(7, history=history, failures=[failure], now=now)
    assert (recent["saved_gib"], recent["completed"], recent["failed"], recent["compression_ratio"]) == (6, 4, 1, 2)
    assert recent["ratio_samples"] == 1
    assert recent["hosts"] == [{"label": "cdn.example", "count": 1}]
    assert recent["failure_categories"] == [{"label": "cdn_rate_limit", "count": 1}]
    broader = analytics_utils.operations_analytics(90, history=history, failures=[failure], now=now)
    assert (broader["saved_gib"], broader["completed"], broader["compression_ratio"]) == (9, 5, 3)
    assert len(broader["daily"]) == 90
