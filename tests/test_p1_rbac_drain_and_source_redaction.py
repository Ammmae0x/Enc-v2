"""Regression tests for P1 RBAC drain enforcement, /pause drain audit,
source-access stderr/header redaction, ranged HTTP validator checks, and
cookie jar isolation."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest
from aiohttp.test_utils import TestClient, TestServer

from bot.config import _bot
from bot.utils import drain_state, http_pool, public_http, ytdlp_utils, ytdlp_worker
from bot.web import rbac, server
from bot.workers.handlers import manage as manage_mod
from bot.workers.handlers import manage_lifecycle


def test_rbac_queue_drain_requires_owner():
    """POST /api/queue/drain must require owner role, matching POST /api/ops/drain."""
    assert rbac.required_permission("POST", "/api/ops/drain") == "owner"
    assert rbac.required_permission("POST", "/api/queue/drain") == "owner"
    assert rbac.role_allows("operator", rbac.required_permission("POST", "/api/queue/drain")) is False
    assert rbac.role_allows("admin", rbac.required_permission("POST", "/api/queue/drain")) is False
    assert rbac.role_allows("owner", rbac.required_permission("POST", "/api/queue/drain")) is True


@pytest.mark.asyncio
async def test_operator_cannot_clear_active_drain_via_queue_resume(monkeypatch):
    """Operators may resume a normal pause, but clearing active maintenance drain requires owner."""
    key_rec = {"id": "op-test", "role": "operator", "label": "op"}
    monkeypatch.setattr(_bot, "draining", True)
    monkeypatch.setattr(_bot, "paused", ["maintenance"])
    monkeypatch.setattr(_bot, "drain_owner", 123456)
    monkeypatch.setattr(rbac, "is_enabled", lambda _s=None: True)
    monkeypatch.setattr(rbac, "is_snapshot_ready", lambda: True)
    monkeypatch.setattr(rbac, "verify_key", lambda tok: key_rec if tok == "op-secret-test" else None)

    from tests.dashboard_client import dashboard_post

    app = server.create_app(token="owner-tok-test")
    async with TestClient(TestServer(app)) as client:
        op_hdrs = {"Authorization": "Bearer op-secret-test"}
        owner_hdrs = {"Authorization": "Bearer owner-tok-test"}
        resp_drain = await dashboard_post(client, "/api/queue/drain", json={}, headers=op_hdrs)
        assert resp_drain.status == 403
        resp = await dashboard_post(client, "/api/queue/resume", json={}, headers=op_hdrs)
        assert resp.status == 403
        assert _bot.draining is True

        # Normal pause (not draining/maintenance) remains resumable by operator.
        monkeypatch.setattr(_bot, "draining", False)
        monkeypatch.setattr(_bot, "paused", [0])
        resp_norm = await dashboard_post(client, "/api/queue/resume", json={}, headers=op_hdrs)
        assert resp_norm.status == 200

        # Owner can still arm and disarm drain via /api/queue/drain and /api/queue/resume.
        resp_owner_drain = await dashboard_post(client, "/api/queue/drain", json={}, headers=owner_hdrs)
        assert resp_owner_drain.status == 200
        assert _bot.draining is True
        resp_owner_resume = await dashboard_post(client, "/api/queue/resume", json={}, headers=owner_hdrs)
        assert resp_owner_resume.status == 200
        assert _bot.draining is False


@pytest.mark.asyncio
async def test_pause_drain_and_cancel_use_drain_state_and_audit(monkeypatch):
    """/pause drain and /pause cancel must go through drain_state.set_drain for audit and drain_owner cleanup."""
    recorded = []
    monkeypatch.setattr(manage_mod, "user_is_owner", lambda _uid: True)
    monkeypatch.setattr(
        drain_state,
        "set_drain",
        lambda enabled, *, owner=None: (recorded.append((enabled, owner)) or "draining"),
    )
    event = SimpleNamespace(sender_id=42, reply=AsyncMock())
    monkeypatch.setattr(_bot, "paused", [])
    monkeypatch.setattr(_bot, "draining", False)
    monkeypatch.setattr(_bot, "drain_owner", None)

    await manage_lifecycle.pause(event, "drain", None)
    monkeypatch.setattr(_bot, "draining", True)
    monkeypatch.setattr(_bot, "paused", ["maintenance"])
    await manage_lifecycle.pause(event, "cancel", None)
    assert recorded == [(True, 42), (False, 42)]


@pytest.mark.asyncio
async def test_merge_streams_suppresses_stderr_in_auth_mode(monkeypatch, tmp_path):
    """Authorized _merge_streams failures must not expose FFmpeg stderr_tail."""
    v = tmp_path / "v.mp4"
    a = tmp_path / "a.m4a"
    v.write_bytes(b"video-data")
    a.write_bytes(b"audio-data")

    class FakeStderr:
        async def read(self, _n=-1):
            return b"secret-token=TOP_SECRET_VALUE from https://private.example/stream"

    class FakeProc:
        returncode = 1
        stderr = FakeStderr()
        pid = 12345

        async def wait(self):
            return 1

    monkeypatch.setattr(ytdlp_utils, "spawn_child", AsyncMock(return_value=FakeProc()))
    monkeypatch.setattr(ytdlp_utils, "_drain_stderr", AsyncMock(return_value=b"secret-token=TOP_SECRET_VALUE"))
    monkeypatch.setattr(ytdlp_utils, "reap_child", AsyncMock())
    monkeypatch.setattr(ytdlp_utils.shutil, "disk_usage", lambda _p: SimpleNamespace(free=10**9))

    with pytest.raises(RuntimeError) as exc_info:
        await ytdlp_utils._merge_streams(
            [{"path": "v.mp4", "vcodec": "h264"}, {"path": "a.m4a", "acodec": "aac"}],
            tmp_path,
            reserve=0,
            auth_mode=True,
        )
    assert "TOP_SECRET_VALUE" not in str(exc_info.value)


def test_scrub_and_redirect_strip_csrf_xsrf_website_tokens():
    """Both worker scrubber and redirect stripper must cover x-csrf-token, x-xsrf-token, and x-website-token."""
    for hdr in ("X-CSRF-Token", "X-XSRF-Token", "X-Website-Token"):
        assert hdr.lower() in public_http._SENSITIVE_REDIRECT_HEADERS
        scrubbed = f"{hdr}: supersecret123"
        scrubbed_json = f'{{"{hdr}": "supersecret123"}}'
        for pat, repl in ytdlp_worker._SCRUB_PATTERNS:
            scrubbed = pat.sub(repl, scrubbed)
            scrubbed_json = pat.sub(repl, scrubbed_json)
        assert "supersecret123" not in scrubbed
        assert "supersecret123" not in scrubbed_json


@pytest.mark.asyncio
async def test_http_pool_uses_dummy_cookie_jar():
    """Shared outbound aiohttp session must not persist cookies across unrelated jobs."""
    await http_pool.close_http_session()
    sess = await http_pool.get_http_session()
    try:
        assert isinstance(sess.cookie_jar, aiohttp.DummyCookieJar)
    finally:
        await http_pool.close_http_session()
