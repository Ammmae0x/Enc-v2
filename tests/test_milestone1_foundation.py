"""Tests for Milestone 1: ES modules, Telegram Mini App auth, PWA, job_timeline, and alerts_hub."""

import hashlib
import hmac
import json
import time
from unittest.mock import AsyncMock, patch
from urllib.parse import urlencode

import pytest
from aiohttp.test_utils import TestClient, TestServer

from bot.config import _bot, conf
from bot.utils import alerts_hub, intel_settings, job_timeline
from bot.web import server, telegram_webapp
from bot.web.server import COOKIE, create_app
from tests.dashboard_client import dashboard_post

SECRET = "m1-test-bearer-secret"
AUTH = {"Authorization": f"Bearer {SECRET}"}


def _sign_init_data(bot_token: str, user: dict, *, auth_date: int | None = None) -> str:
    fields = {
        "auth_date": str(int(time.time() if auth_date is None else auth_date)),
        "query_id": "AAHdF6IQAAAAAN0XohDhrOrc",
        "user": json.dumps(user, separators=(",", ":")),
    }
    check = "\n".join(f"{k}={fields[k]}" for k in sorted(fields))
    secret_key = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
    fields["hash"] = hmac.new(secret_key, check.encode("utf-8"), hashlib.sha256).hexdigest()
    return urlencode(fields)


def test_milestone1_defaults_are_all_off():
    for key in ("job_timeline_enabled", "alerts_hub_enabled", "telegram_webapp_enabled"):
        assert intel_settings.DEFAULTS[key] is False
        assert intel_settings.validate(key, "on") is True
        assert intel_settings.validate(key, "off") is False


def test_job_timeline_zero_overhead_when_disabled_and_bounded_when_enabled(monkeypatch):
    job_timeline.reset_memory()
    monkeypatch.setattr(_bot, "job_timeline_enabled", False, raising=False)
    assert job_timeline.record_event("j1", "queued", detail="ignored") is None
    assert job_timeline.list_timelines() == []
    snap = job_timeline.snapshot()
    assert snap["enabled"] is False and snap["items"] == []

    monkeypatch.setattr(_bot, "job_timeline_enabled", True, raising=False)
    for i in range(job_timeline.MAX_EVENTS_PER_JOB + 5):
        job_timeline.record_event(
            "job-1",
            "encoded" if i else "queued",
            duration_ms=100 + i,
            peak_ram_mb=210.5,
            avg_fps=34.2,
            ffmpeg_args=["ffmpeg", "-i", "in.mkv", "-crf", "24", "out.mkv"],
            meta={"name": "ep01.mkv", "preset": "hevc_bal", "crf": 24, "history_id": "hist123"},
        )
    tl = job_timeline.get_timeline("hist123")
    assert tl is not None
    assert len(tl["events"]) == job_timeline.MAX_EVENTS_PER_JOB
    assert tl["events"][-1]["ffmpeg_args_hash"]
    assert len(tl["events"][-1]["ffmpeg_args_hash"]) == 12

    replay = job_timeline.build_replay_spec("hist123", preset="av1_fast", crf=28)
    assert replay["preset"] == "av1_fast"
    assert replay["crf"] == 28.0

    with pytest.raises(ValueError):
        job_timeline.record_event("job-2", "not_a_real_stage")

    # Enforce MAX_JOBS cap
    for idx in range(job_timeline.MAX_JOBS + 15):
        job_timeline.record_event(f"bulk-{idx}", "queued", detail="x" * 100)
    assert len(job_timeline.list_timelines(limit=500)) <= job_timeline.MAX_JOBS
    encoded = json.dumps(job_timeline.list_timelines(limit=500), separators=(",", ":")).encode()
    assert len(encoded) <= job_timeline.MAX_STORE_BYTES
    job_timeline.reset_memory()


@pytest.mark.asyncio
async def test_alerts_hub_conditions_formatting_and_cooldown(monkeypatch):
    alerts_hub.reset_memory()
    monkeypatch.setattr(conf, "alerts_hub_enabled", False, raising=False)
    assert await alerts_hub.evaluate_and_notify({"disk_pct": 99}) == 0

    conds = alerts_hub.detect_conditions(
        {
            "disk_pct": 96.2,
            "oom_events_recent": 3,
            "queue_length": 4,
            "paused": False,
            "queue_stalled_seconds": 3600,
            "recent_failures": 5,
        }
    )
    types = {c[0] for c in conds}
    assert types == {"disk_pressure", "oom_storm", "stalled_queue", "encode_failure_burst"}

    body, headers = alerts_hub.format_payload(
        {"name": "wh1", "channel": "webhook", "secret": "topsecret"},
        "disk_pressure",
        "Disk full soon",
        severity="crit",
    )
    expected = "sha256=" + hmac.new(b"topsecret", body, hashlib.sha256).hexdigest()
    assert headers["X-Enc-Signature"] == expected

    d_body, _ = alerts_hub.format_payload({"name": "d1", "channel": "discord"}, "oom_storm", "OOM!")
    assert json.loads(d_body)["allowed_mentions"] == {"parse": []}

    n_body, n_hdr = alerts_hub.format_payload({"name": "n1", "channel": "ntfy"}, "disk_pressure", "Low", severity="crit")
    assert n_hdr["Priority"] == "5" and b"disk_pressure" in n_body

    # Cooldown deduplicates repeated sends inside window
    rule = {"name": "tg1", "channel": "telegram", "enabled": True, "events": ["disk_pressure"], "cooldown_sec": 300}
    mock_send = AsyncMock()
    with patch("bot.pyro.send_message", mock_send), patch("bot.web.intake._primary_owner_id", return_value=42):
        assert await alerts_hub.dispatch_rule(rule, "disk_pressure", "warn 1", now=100.0) is True
        assert await alerts_hub.dispatch_rule(rule, "disk_pressure", "warn 2", now=200.0) is False
        assert await alerts_hub.dispatch_rule(rule, "disk_pressure", "warn 3", now=401.0) is True
    assert mock_send.await_count == 2
    alerts_hub.reset_memory()


def test_telegram_init_data_verification():
    token = "123456:TEST-BOT-TOKEN"
    init = _sign_init_data(token, {"id": 999, "username": "owner"})
    parsed = telegram_webapp.verify_init_data(init, token, owner_raw="111 999")
    assert parsed["user_id"] == 999

    # Tampered signature fails
    bad = init[:-1] + ("0" if init[-1] != "0" else "1")
    with pytest.raises(ValueError):
        telegram_webapp.verify_init_data(bad, token, owner_raw="999")

    # Wrong owner fails closed
    with pytest.raises(PermissionError):
        telegram_webapp.verify_init_data(init, token, owner_raw="111")

    # Empty allowlist fails closed
    with pytest.raises(PermissionError):
        telegram_webapp.verify_init_data(init, token, owner_raw="")

    # Expired auth_date rejected
    old = _sign_init_data(token, {"id": 999}, auth_date=int(time.time()) - 90000)
    with pytest.raises(ValueError):
        telegram_webapp.verify_init_data(old, token, owner_raw="999")

    # Future skew rejected
    future = _sign_init_data(token, {"id": 999}, auth_date=int(time.time()) + 300)
    with pytest.raises(ValueError):
        telegram_webapp.verify_init_data(future, token, owner_raw="999")


@pytest.mark.asyncio
async def test_server_pwa_es_modules_and_telegram_login(monkeypatch):
    monkeypatch.setattr(conf, "BOT_TOKEN", "123456:TEST-BOT-TOKEN", raising=False)
    monkeypatch.setattr(conf, "OWNER", "777", raising=False)
    monkeypatch.setattr(_bot, "telegram_webapp_enabled", False, raising=False)
    monkeypatch.setattr(_bot, "job_timeline_enabled", False, raising=False)

    async with TestClient(TestServer(create_app(SECRET))) as client:
        # Public PWA assets
        assert (await client.get("/manifest.webmanifest")).status == 200
        sw = await client.get("/sw.js")
        assert sw.status == 200 and sw.headers.get("Service-Worker-Allowed") == "/"
        for icon in ("/icon-192.png", "/icon-512.png"):
            res = await client.get(icon)
            assert res.status == 200 and res.content_type == "image/png"

        # JS modules require authentication and reject traversal / unknown paths
        assert (await client.get("/js/ui.js")).status == 401
        assert (await client.get("/js/ui.js", headers=AUTH)).status == 200
        assert (await client.get("/js/views/studio.js", headers=AUTH)).status == 200
        assert (await client.get("/js/../auth.py", headers=AUTH)).status == 404
        assert (await client.get("/js/does_not_exist.js", headers=AUTH)).status == 404

        # Telegram WebApp login is disabled (403) by default
        init = _sign_init_data("123456:TEST-BOT-TOKEN", {"id": 777})
        assert (
            await dashboard_post(client, "/api/auth/telegram", json={"init_data": init}, headers={"X-Enc-Dashboard": "1"})
        ).status == 403

        # Requires X-Enc-Dashboard header even when enabled
        monkeypatch.setattr(_bot, "telegram_webapp_enabled", True, raising=False)
        assert (await client.post("/api/auth/telegram", json={"init_data": init})).status == 403

        # Valid initData exchanges cleanly for a session cookie
        r_ok = await dashboard_post(client,
            "/api/auth/telegram",
            json={"init_data": init},
            headers={"X-Enc-Dashboard": "1"},
        )
        assert r_ok.status == 200
        assert COOKIE in r_ok.cookies

        # New Milestone 1 read endpoints respond cleanly
        assert (await (await client.get("/api/timelines")).json())["enabled"] is False
        assert (await (await client.get("/api/alerts")).json())["enabled"] is False
        assert all(name in server.JS_MODULES for name in ("api.js", "store.js", "ui.js", "router.js", "charts.js"))
