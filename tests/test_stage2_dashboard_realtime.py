"""Stage 2 tests: SSE /api/stream, live scrubbed log ring, and Mobile PWA assets."""

from __future__ import annotations

import asyncio
import json
import logging

import pytest
from aiohttp.test_utils import TestClient, TestServer

from bot.config import conf
from bot.utils import log_utils
from bot.web.server import (
    COOKIE,
    MAX_SSE_STREAMS_KEY,
    SSE_INTERVAL_KEY,
    SSE_KEEPALIVE_KEY,
    create_app,
)
from tests.dashboard_client import dashboard_post

SECRET = "stage2-dashboard-secret-token"
AUTH = {"Authorization": "Bearer " + SECRET}


async def _read_sse_event(content, timeout: float = 2.0) -> tuple[str | None, str]:
    """Read a single SSE frame (event/data or comment line) from an aiohttp StreamReader."""
    event_name: str | None = None
    data_lines: list[str] = []
    while True:
        raw = await asyncio.wait_for(content.readline(), timeout=timeout)
        if not raw:
            return event_name, "\n".join(data_lines)
        line = raw.decode("utf-8").rstrip("\r\n")
        if not line:
            if event_name is not None or data_lines:
                return event_name, "\n".join(data_lines)
            continue
        if line.startswith(":"):
            return "comment", line[1:].strip()
        if line.startswith("event:"):
            event_name = line.split(":", 1)[1].strip()
        elif line.startswith("data:"):
            data_lines.append(line.split(":", 1)[1].strip())


@pytest.fixture
async def client():
    app = create_app(SECRET)
    app[SSE_INTERVAL_KEY] = 0.05
    app[SSE_KEEPALIVE_KEY] = 0.2
    async with TestClient(TestServer(app)) as c:
        yield c


async def test_sse_stream_requires_auth_and_frames_once(client):
    assert (await client.get("/api/stream")).status == 401
    assert (await client.get("/api/stream?once=1")).status == 401

    log_utils.clear_live_log_ring()
    logging.getLogger("test.stage2.once").info("Stage2 SSE bootstrap message")

    async with client.get("/api/stream?once=1", headers=AUTH) as resp:
        assert resp.status == 200
        assert resp.content_type == "text/event-stream"
        csp = resp.headers.get("Content-Security-Policy", "")
        assert "default-src 'self'" in csp
        assert "img-src 'self' data:" in csp
        assert "unsafe-inline" not in csp

        ev1, data1 = await _read_sse_event(resp.content)
        assert ev1 == "overview"
        ov = json.loads(data1)
        assert "memory" in ov and "queue_length" in ov and "stages" in ov

        ev2, data2 = await _read_sse_event(resp.content)
        assert ev2 == "logs"
        logs_payload = json.loads(data2)
        assert logs_payload["reset"] is True
        assert any("Stage2 SSE bootstrap message" in r["message"] for r in logs_payload["entries"])


async def test_sse_stream_realtime_updates_keepalive_cap_and_shutdown(monkeypatch):
    from bot.web import api as web_api

    app = create_app(SECRET)
    app[SSE_INTERVAL_KEY] = 0.05
    app[SSE_KEEPALIVE_KEY] = 0.2
    app[MAX_SSE_STREAMS_KEY] = 2

    state = {"queue_length": 0, "state": "running"}

    def fake_overview():
        return {
            "state": state["state"],
            "queue_length": state["queue_length"],
            "uptime_seconds": 12.3,
            "memory": {"used_bytes": 100, "limit_bytes": 1000, "pct": 10.0},
            "disk": {"used_bytes": 200, "limit_bytes": 1000, "free_bytes": 800, "pct": 20.0},
            "stages": {"download": None, "encode": None, "upload": None},
        }

    monkeypatch.setattr(web_api, "overview", fake_overview)
    log_utils.clear_live_log_ring()

    async with TestClient(TestServer(app)) as client:
        # Open stream 1 and verify initial events
        resp1 = await client.get("/api/stream", headers=AUTH)
        assert resp1.status == 200
        ev1, data1 = await _read_sse_event(resp1.content)
        ev2, _ = await _read_sse_event(resp1.content)
        assert (ev1, ev2) == ("overview", "logs")
        assert json.loads(data1)["queue_length"] == 0

        # Trigger overview state change -> expect updated `overview` event
        state["queue_length"] = 3
        ev_ov, data_ov = await _read_sse_event(resp1.content, timeout=1.5)
        assert ev_ov == "overview"
        assert json.loads(data_ov)["queue_length"] == 3

        # Emit a fresh INFO log and expect an incremental `logs` event with reset=False
        logging.getLogger("test.stage2.live").info("Incremental SSE ping 9911")
        found_log = False
        for _ in range(8):
            ev, data = await _read_sse_event(resp1.content, timeout=1.5)
            if ev == "logs":
                payload = json.loads(data)
                if not payload["reset"] and any(
                    "Incremental SSE ping 9911" in r["message"] for r in payload["entries"]
                ):
                    found_log = True
                    break
        assert found_log, "Expected incremental SSE logs frame"

        # Wait briefly for a keepalive comment when nothing changes
        got_keepalive = False
        for _ in range(6):
            ev, data = await _read_sse_event(resp1.content, timeout=1.5)
            if ev == "comment" and "keepalive" in data:
                got_keepalive = True
                break
        assert got_keepalive, "Expected SSE keepalive comment"
        # A comment alone is invisible to EventSource listeners. The adjacent
        # heartbeat confirms the server successfully checked an unchanged snapshot.
        ev, data = await _read_sse_event(resp1.content, timeout=1.5)
        assert ev == "heartbeat" and json.loads(data) == {"uptime_seconds": 12.3}

        # Open stream 2 (reaches max_sse_streams=2), then stream 3 must fail with 429
        resp2 = await client.get("/api/stream", headers=AUTH)
        assert resp2.status == 200
        await _read_sse_event(resp2.content)

        resp3 = await client.get("/api/stream", headers=AUTH)
        assert resp3.status == 429
        await resp3.release()

        # Leave resp1 and resp2 open during server shutdown to confirm graceful non-hanging exit
        resp1.close()
        resp2.close()


async def test_live_log_ring_bounds_scrubbing_filtering_and_clear(client, monkeypatch):
    monkeypatch.setattr(conf, "WEB_DASHBOARD_TOKEN", "SuperSecretDashTok999")
    log_utils.clear_live_log_ring()
    logger = logging.getLogger("test.stage2.ring")
    logger.setLevel(logging.INFO)

    # Emit secret-bearing entries and verify redaction
    logger.info(
        "Auth bot=123456789:AAH_FakeTelegramBotTokenSecret12345 "
        "hdr=Bearer eyJhbGciOiJIUzI1NiJ9.payload "
        "db=mongodb+srv://admin:TopSecretPass@cluster.example/enc "
        "url=https://user:UrlSecretPass@media.example/a.mkv "
        "api_key=sk_live_987654321 raw=SuperSecretDashTok999"
    )
    logger.warning("Low RAM threshold reached")
    logger.error("Encoder crashed on bad stream")

    entries = log_utils.get_recent_live_logs(limit=20)
    assert len(entries) >= 3
    joined = "\n".join(e["message"] for e in entries)
    for forbidden in (
        "AAH_FakeTelegramBotTokenSecret12345",
        "eyJhbGciOiJIUzI1NiJ9",
        "TopSecretPass",
        "UrlSecretPass",
        "sk_live_987654321",
        "SuperSecretDashTok999",
    ):
        assert forbidden not in joined
    assert "[REDACTED_BOT_TOKEN]" in joined
    assert "[REDACTED]" in joined

    # Level filters
    warns = log_utils.get_recent_live_logs(limit=20, level="WARN")
    assert all(e["level"] == "WARNING" for e in warns)
    assert any("Low RAM threshold" in e["message"] for e in warns)

    errs = log_utils.get_recent_live_logs(limit=20, level="ERROR")
    assert all(e["level"] in ("ERROR", "CRITICAL") for e in errs)
    assert any("Encoder crashed" in e["message"] for e in errs)

    # Bound check: push 270 entries and verify ring stays capped at 250
    for i in range(270):
        logger.info("ring-bound-entry-%d", i)
    bounded = log_utils.get_recent_live_logs(limit=500)
    assert len(bounded) == log_utils._LIVE_LOG_RING_MAXLEN == 250
    assert "ring-bound-entry-269" in bounded[-1]["message"]
    assert all("ring-bound-entry-0" != e["message"] for e in bounded)

    # Verify /api/ops exposes live logs and /api/ops/clear_logs clears them
    snap = await (await client.get("/api/ops", headers=AUTH)).json()
    assert snap["log_count"] == 250
    assert snap["log_seq"] == log_utils.get_live_log_seq()

    # CSRF check on /api/ops/clear_logs
    login_res = await dashboard_post(client,
        "/login",
        data={"token": SECRET},
        headers={},
        allow_redirects=False,
    )
    assert login_res.status == 303 and COOKIE in login_res.cookies
    assert (
        await dashboard_post(client,
            "/api/ops/clear_logs",
            json={},
            headers={"Origin": "null", "X-Enc-Dashboard": "1"},
        )
    ).status == 403
    assert (await client.post("/api/ops/clear_logs", json={})).status == 403

    # Authenticated clear works
    assert (
        await dashboard_post(client, "/api/ops/clear_logs", headers=AUTH, json={})
    ).status == 200
    after = await (await client.get("/api/ops", headers=AUTH)).json()
    assert after["log_count"] == 0 and after["logs"] == []
    assert after["log_seq"] == 0


async def test_pwa_manifest_icon_and_html_meta(client):
    # Public PWA assets accessible without auth
    manifest_res = await client.get("/manifest.webmanifest")
    assert manifest_res.status == 200
    assert manifest_res.content_type == "application/manifest+json"
    manifest = json.loads(await manifest_res.text())
    assert manifest["name"] == "Enc-v2 Operations"
    assert manifest["short_name"] == "Enc-v2"
    assert manifest["display"] == "standalone"
    assert manifest["start_url"] == "/"
    assert any(icon["src"] == "/icon.svg" for icon in manifest["icons"])

    icon_res = await client.get("/icon.svg")
    assert icon_res.status == 200
    assert icon_res.content_type == "image/svg+xml"
    icon_text = await icon_res.text()
    assert "<svg" in icon_text and "</svg>" in icon_text

    # Verify login.html and index.html link PWA metadata and keep strict CSP
    login_res = await client.get("/login")
    assert login_res.status == 200
    login_html = await login_res.text()
    for needle in (
        'rel="manifest"',
        "/manifest.webmanifest",
        'rel="icon"',
        "/icon.svg",
        'name="theme-color"',
        'name="apple-mobile-web-app-capable"',
    ):
        assert needle in login_html

    index_res = await client.get("/", headers=AUTH)
    assert index_res.status == 200
    csp = index_res.headers.get("Content-Security-Policy", "")
    assert "default-src 'self'" in csp
    assert "style-src 'self'" in csp
    assert "img-src 'self' data:" in csp
    assert "unsafe-inline" not in csp and "unsafe-eval" not in csp
    index_html = await index_res.text()
    for needle in (
        'rel="manifest"',
        "/manifest.webmanifest",
        'rel="icon"',
        "/icon.svg",
        'name="theme-color"',
        'name="apple-mobile-web-app-capable"',
    ):
        assert needle in index_html


async def test_sse_log_burst_retains_every_available_entry(client):
    log_utils.clear_live_log_ring()
    async with client.get("/api/stream", headers=AUTH) as response:
        assert (await _read_sse_event(response.content))[0] == "overview"
        assert (await _read_sse_event(response.content))[0] == "logs"
        logger = logging.getLogger("test.stage2.burst")
        for idx in range(175):
            logger.info("synthetic-burst-%03d", idx)
        expected = {f"synthetic-burst-{idx:03d}" for idx in range(175)}
        actual = set()
        for _ in range(5):
            event, data = await _read_sse_event(response.content)
            if event == "logs":
                actual.update(
                    row["message"] for row in json.loads(data)["entries"]
                    if row["logger"] == "test.stage2.burst"
                )
            if actual == expected:
                break
        assert actual == expected


def test_live_logs_cursor_does_not_advance_past_the_snapshot(monkeypatch):
    from bot.web import ops

    snapshot = [{"seq": 101, "message": "fixture message"}]
    monkeypatch.setattr(log_utils, "get_recent_live_logs", lambda **_kwargs: snapshot)
    monkeypatch.setattr(log_utils, "get_live_log_seq", lambda: 102)

    entries, seq = ops.live_logs_since(100)
    assert entries == snapshot
    assert seq == 101
    snapshot.clear()
    assert ops.live_logs_since(101) == ([], 101)


def test_ops_log_snapshot_cursor_matches_included_entries(monkeypatch):
    from bot.web import ops

    # Simulate a concurrent append between the tail read and cursor read.
    snapshot = [{"seq": 101, "message": "fixture message"}]
    monkeypatch.setattr(log_utils, "get_recent_live_logs", lambda **_kwargs: snapshot)
    monkeypatch.setattr(log_utils, "get_live_log_seq", lambda: 102)
    result = ops.ops_snapshot()
    assert result["logs"] == snapshot
    assert result["log_seq"] == 101


def test_ops_empty_log_snapshot_does_not_skip_concurrent_append(monkeypatch):
    from bot.web import ops

    seq = 101

    def read_empty(**_kwargs):
        nonlocal seq
        seq = 102  # Append immediately after taking the empty snapshot.
        return []

    monkeypatch.setattr(log_utils, "get_recent_live_logs", read_empty)
    monkeypatch.setattr(log_utils, "get_live_log_seq", lambda: seq)
    result = ops.ops_snapshot()
    assert result["logs"] == []
    assert result["log_seq"] == 0  # No included sequence, as with an SSE reset.
    next_entry = {"seq": seq, "message": "new fixture message"}
    monkeypatch.setattr(log_utils, "get_recent_live_logs", lambda **kwargs: [next_entry] if kwargs["since_seq"] < seq else [])
    assert ops.live_logs_since(result["log_seq"]) == ([next_entry], seq)


def test_ops_error_count_and_rows_use_one_ring_snapshot(monkeypatch):
    from bot.web import ops

    reads = []
    snapshot = [{"message": f"fixture {i}"} for i in range(60)]

    def read_errors(limit):
        reads.append(limit)
        # A clear between independent reads otherwise produces an impossible count.
        return snapshot[-limit:] if len(reads) == 1 else []

    monkeypatch.setattr(log_utils, "get_recent_error_logs", read_errors)
    result = ops.ops_snapshot()
    assert result["error_count"] == 60
    assert result["errors"] == list(reversed(snapshot[-50:]))
    assert reads == [100]
