"""Regression tests for download engine deep audit, circuit breaker hardening, pooling, and bounds."""

from __future__ import annotations

import asyncio
import email.utils
import io
import socket
import ssl

import aiohttp
import pytest
from aiohttp import web

from bot.utils import host_circuit_breaker as hcb
from bot.utils import host_telemetry as ht
from bot.utils import intel_settings
from bot.utils import media_registry as mr
from bot.utils import public_http
from bot.utils import transfer_watchdog as wd
from bot.utils import ytdlp_worker
from bot.web import intake
from bot.workers.downloaders import download as _dl_facade  # noqa: F401
from bot.workers.downloaders import download_direct as dd


def _make_direct(uri: str, dl_folder: str):
    obj = dd.DirectHTTP()
    obj.uri = uri
    obj.dl_folder = dl_folder
    obj.is_cancelled = False
    obj.download_error = None
    obj.content_disposition = None
    obj.resolved_meta = {}
    obj.path = None
    return obj


class _LoopbackResolver(aiohttp.abc.AbstractResolver):
    async def resolve(self, host, port=0, family=socket.AF_INET):
        return [
            {
                "hostname": host,
                "host": "127.0.0.1",
                "port": port,
                "family": socket.AF_INET,
                "proto": 0,
                "flags": 0,
            }
        ]

    async def close(self):
        return None


# ---------------------------------------------------------------------------
# 1. HostCircuitBreaker: probe TTL, prefetch yield, pacing, Retry-After, errors
# ---------------------------------------------------------------------------


def test_stuck_half_open_probe_recovers_after_ttl():
    clock = [0.0]
    cb = hcb.HostCircuitBreaker(lambda: clock[0], probe_ttl_s=120.0)
    for _ in range(3):
        cb.record("stuck.example", "5xx")
    assert not cb.admit("stuck.example")
    clock[0] = 61.0
    assert cb.admit("stuck.example")
    assert not cb.admit("stuck.example")
    # Simulate caller crash without calling record(host, None)
    clock[0] = 180.0
    assert not cb.admit("stuck.example")
    clock[0] = 181.5
    assert cb.admit("stuck.example")


def test_slot_context_releases_probe_and_in_flight_on_exception():
    clock = [0.0]
    cb = hcb.HostCircuitBreaker(lambda: clock[0], probe_ttl_s=120.0, max_concurrency=2)
    for _ in range(3):
        cb.record("slot.example", "5xx")
    clock[0] = 61.0
    with pytest.raises(RuntimeError, match="boom"):
        with cb.slot("slot.example") as admitted:
            assert admitted is True
            assert not cb.admit("slot.example")
            raise RuntimeError("boom")
    # Probe and slot must be immediately released after exception
    snap = cb.snapshot()
    assert snap[0]["in_flight"] == 0
    assert snap[0]["probe_active"] is False
    assert cb.admit("slot.example")


def test_prefetch_yields_to_foreground_and_never_steals_probe():
    clock = [0.0]
    cb = hcb.HostCircuitBreaker(lambda: clock[0], max_concurrency=4, post_429_pace_s=2.0)
    assert cb.admit("cdn.example", prefetch=True)
    with cb.slot("cdn.example", prefetch=False) as fg_ok:
        assert fg_ok is True
        assert cb.admit("cdn.example", prefetch=True) is False
    assert cb.admit("cdn.example", prefetch=True) is True

    # Trip circuit and advance past cooldown -> only foreground may probe
    for _ in range(3):
        cb.record("cdn.example", "429")
    clock[0] = cb.cooldown("cdn.example") + 1.0
    assert cb.admit("cdn.example", prefetch=True) is False
    assert cb.admit("cdn.example", prefetch=False) is True
    # Probe succeeds -> enters gentle recovery ramp; prefetch still yields
    cb.record("cdn.example")
    assert cb.admit("cdn.example", prefetch=True) is False


def test_post_429_adaptive_recovery_pacing_and_range_cap():
    clock = [0.0]
    cb = hcb.HostCircuitBreaker(lambda: clock[0], max_concurrency=4, post_429_pace_s=2.0)
    assert cb.range_concurrency_cap("healthy.example") is None

    cb.record("pace.example", "429", retry_after=30)
    clock[0] = cb.cooldown("pace.example") + 1.0
    assert cb.admit("pace.example") is True
    assert cb.range_concurrency_cap("pace.example") == 1
    cb.record("pace.example")

    # First post-recovery request admitted; immediate burst paced out
    assert cb.admit("pace.example") is True
    assert sum(1 for _ in range(49) if cb.admit("pace.example")) == 0
    assert cb.range_concurrency_cap("pace.example") == 1

    # Advance past pacing intervals and record clean completions to ramp back up
    clock[0] += 2.1
    cb.record("pace.example")
    assert cb.range_concurrency_cap("pace.example") == 2
    clock[0] += 1.1
    cb.record("pace.example")
    assert cb.range_concurrency_cap("pace.example") == 4
    cb.record("pace.example")
    assert cb.range_concurrency_cap("pace.example") is None


def test_parse_retry_after_clamps_case_insensitive_and_http_date():
    now_wall = 1_800_000_000.0
    assert hcb.parse_retry_after({"Retry-After": "999999999"}) == hcb.MAX_RETRY_AFTER_S
    assert hcb.parse_retry_after({"retry-after": "120"}) == 120.0
    assert hcb.parse_retry_after({"Retry-After": "NaN"}) == 0.0
    assert hcb.parse_retry_after({"Retry-After": "inf"}) == 0.0
    assert hcb.parse_retry_after({"Retry-After": "-10"}) == 0.0
    future_hdr = email.utils.formatdate(now_wall + 90.0, usegmt=True)
    parsed = hcb.parse_retry_after({"RETRY-AFTER": future_hdr}, now_wall=now_wall)
    assert 88.0 <= parsed <= 91.0


def test_error_classification_avoids_filename_false_positives_and_handles_401_tls():
    class MockErr(Exception):
        def __init__(self, msg, status=None):
            super().__init__(msg)
            self.status = status

    assert hcb._failure(MockErr("Connection reset on video 14032.mp4")) is None
    assert hcb._failure(ConnectionResetError("Connection reset on video 14032.mp4")) == "network"
    assert hcb._failure(MockErr("Stream failed for clip_4290.mp4")) is None
    assert hcb._failure(MockErr("Server returned error on /private/clip")) is None
    assert hcb._failure(MockErr("HTTP 401 Unauthorized", 401)) == "401"
    assert hcb._failure(MockErr("HTTP 403 Forbidden", 403)) == "403"
    assert hcb._failure(MockErr("HTTP 429 Too Many Requests", 429)) == "429"
    assert hcb._failure(MockErr("HTTP 503 Service Unavailable", 503)) == "5xx"
    assert hcb._failure(MockErr("HTTP 404 Not Found", 404)) is None
    assert hcb._failure(ssl.SSLError("certificate verify failed")) == "tls"

    assert mr.classify_media_error("HTTP 401 Unauthorized", http_status=401)["category"] == "auth_required"
    assert mr.classify_media_error("certificate verify failed")["category"] == "tls_error"
    assert mr.classify_media_error("Failed at https://cdn.example/403/429/clip")["category"] == "failed"


async def test_with_mirrors_stops_on_401_and_clamps_lowercase_retry_after(monkeypatch):
    cb = hcb.HostCircuitBreaker()
    monkeypatch.setattr(hcb, "mirrors", lambda _: ("https://mirror.example/v/abc",))

    async def validate(u, **_kw):
        return u

    monkeypatch.setattr(intake, "resolve_and_validate_public_http_url", validate)

    seen = []

    class Fake401(Exception):
        status = 401

    async def op_401(u):
        seen.append(u)
        raise Fake401("HTTP 401 Unauthorized")

    with pytest.raises(Fake401):
        await hcb.with_mirrors("https://origin.example/v/abc", op_401, registry=cb)
    assert seen == ["https://origin.example/v/abc"]

    class Fake429(Exception):
        status = 429
        headers = {"retry-after": "99999999"}

    async def op_429(_u):
        raise Fake429("HTTP 429")

    with pytest.raises(Fake429):
        await hcb.with_mirrors("https://rate.example/v/abc", op_429, registry=cb)
    assert cb.cooldown("rate.example") <= hcb.MAX_RETRY_AFTER_S
    assert cb.cooldown("rate.example") >= hcb.MAX_RETRY_AFTER_S - 5.0


def test_host_telemetry_exposes_error_counts_and_summary():
    ht.clear_host_telemetry()
    ht.record_download_event("alpha.example", ok=True, speed_mbs=12.5, size_mb=50.0, mode="direct-ranged-4")
    ht.record_download_event("alpha.example", ok=False, mode="direct-http", error_category="rate_limited")
    ht.record_download_event("alpha.example", ok=False, mode="direct-http", error_category="rate_limited")
    snap = ht.get_host_health_snapshot()
    assert snap["summary"]["total_hosts"] >= 1
    row = next(item for item in snap["hosts"] if item["host"] == "alpha.example")
    assert row["error_counts"] == {"rate_limited": 2}
    assert row["top_error_category"] == "rate_limited"
    ht.clear_host_telemetry()


def test_intel_settings_dl_pacing_defaults_and_validation():
    assert intel_settings.DEFAULTS["dl_per_host_concurrency"] == 4
    assert intel_settings.DEFAULTS["dl_post_429_pace_s"] == 2.0
    assert intel_settings.DEFAULTS["dl_probe_ttl_s"] == 120
    assert intel_settings.DEFAULTS["hd_video_cover"] is True
    assert intel_settings.DEFAULTS["hd_photo_mode"] == "hd"
    assert intel_settings.validate("dl_per_host_concurrency", "2") == 2
    assert intel_settings.validate("dl_post_429_pace_s", "0") == 0.0
    with pytest.raises(ValueError):
        intel_settings.validate("dl_per_host_concurrency", "99")


# ---------------------------------------------------------------------------
# 2. DirectHTTP loopback hostile-network & resume safety
# ---------------------------------------------------------------------------


async def test_direct_http_hostile_network_and_resume(tmp_path, monkeypatch):
    from bot.config import conf
    from bot.utils import http_pool

    monkeypatch.setattr(conf, "DISK_MIN_FREE_GB", 0)
    mp4_head = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2avc1mp41"
    full_payload = mp4_head + b"\xab" * ((2 << 20) - len(mp4_head))
    block_1m = mp4_head + b"\xab" * ((1 << 20) - len(mp4_head))
    plain_1m = b"\xcd" * (1 << 20)
    reset_calls = [0]

    async def split_html(_req):
        resp = web.StreamResponse(status=200, headers={"Content-Type": "application/octet-stream"})
        await resp.prepare(_req)
        for part in (b"<!DO", b"CTYPE ", b"html><html>challenge</html>"):
            await resp.write(part)
        await resp.write_eof()
        return resp

    async def mismatch_etag(req):
        total = 10 << 20
        rng = req.headers.get("Range")
        if rng and rng.startswith("bytes="):
            start_s, end_s = rng[6:].split("-", 1)
            start = int(start_s)
            end = int(end_s) if end_s else total - 1
            resp = web.StreamResponse(
                status=206,
                headers={
                    "Content-Type": "video/mp4",
                    "Accept-Ranges": "bytes",
                    "ETag": '"v2-changed"',
                    "Content-Range": f"bytes {start}-{end}/{total}",
                    "Content-Length": str(end - start + 1),
                },
            )
            await resp.prepare(req)
            await resp.write(b"\xfe" * (end - start + 1))
            await resp.write_eof()
            return resp
        return web.Response(
            body=block_1m + plain_1m * 9,
            headers={
                "Content-Type": "video/mp4",
                "Accept-Ranges": "bytes",
                "ETag": '"v1-orig"',
            },
        )

    async def reset_with_range(req):
        reset_calls[0] += 1
        rng = req.headers.get("Range")
        if rng and rng.startswith("bytes="):
            start_s, end_s = rng[6:].split("-", 1)
            start = int(start_s)
            end = int(end_s) if end_s else len(full_payload) - 1
            chunk = full_payload[start : end + 1]
            return web.Response(
                status=206,
                body=chunk,
                headers={
                    "Content-Type": "video/mp4",
                    "Accept-Ranges": "bytes",
                    "ETag": '"resume-v1"',
                    "Content-Range": f"bytes {start}-{end}/{len(full_payload)}",
                },
            )
        resp = web.StreamResponse(
            status=200,
            headers={
                "Content-Type": "video/mp4",
                "Accept-Ranges": "bytes",
                "ETag": '"resume-v1"',
                "Content-Length": str(len(full_payload)),
            },
        )
        await resp.prepare(req)
        await resp.write(full_payload[: 1 << 20])
        if req.transport is not None:
            req.transport.abort()
        return resp

    async def slow(_req):
        resp = web.StreamResponse(
            status=200,
            headers={"Content-Type": "video/mp4", "Content-Length": "1048576"},
        )
        await resp.prepare(_req)
        await resp.write(mp4_head)
        try:
            await asyncio.sleep(5.0)
        except (ConnectionError, asyncio.CancelledError):
            pass
        return resp

    app = web.Application()
    app.router.add_get("/split_html", split_html)
    app.router.add_get("/mismatch_etag", mismatch_etag)
    app.router.add_get("/reset_resume", reset_with_range)
    app.router.add_get("/slow", slow)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]

    async def allow_local(url, **_kw):
        return url

    connector = aiohttp.TCPConnector(resolver=_LoopbackResolver(), limit=8)
    async with aiohttp.ClientSession(connector=connector) as session:
        async def get_sess():
            return session

        monkeypatch.setattr(intake, "resolve_and_validate_public_http_url", allow_local)
        monkeypatch.setattr(http_pool, "get_http_session", get_sess)

        try:
            # 1. Split HTML first chunk must be rejected, zero leftover
            d1_dir = tmp_path / "split"
            d1_dir.mkdir()
            d1 = _make_direct(f"http://127.0.0.1:{port}/split_html", str(d1_dir))
            with pytest.raises(RuntimeError, match="HTML/challenge"):
                await d1._fetch_http(d1.uri, "split.mp4", None)
            assert list(d1_dir.iterdir()) == []

            # 2. Mismatched ETag on 206 falls back to clean 200 OK without poisoned bytes
            d2_dir = tmp_path / "etag"
            d2_dir.mkdir()
            d2 = _make_direct(f"http://127.0.0.1:{port}/mismatch_etag", str(d2_dir))
            res2 = await d2._fetch_http(d2.uri, "etag.mp4", None)
            assert res2.total_length == 10 << 20
            assert b"\xfe" not in (d2_dir / "etag.mp4").read_bytes()[:4096]

            # 3. Mid-stream TCP reset with strong ETag resumes via Range
            d3_dir = tmp_path / "resume"
            d3_dir.mkdir()
            d3 = _make_direct(f"http://127.0.0.1:{port}/reset_resume", str(d3_dir))
            res3 = await d3._fetch_http(d3.uri, "resume.mp4", None)
            assert res3.total_length == len(full_payload)
            assert (d3_dir / "resume.mp4").read_bytes() == full_payload
            assert reset_calls[0] == 2

            # 4. Slowloris triggers TransferStalled cleanly with zero leftovers
            d4_dir = tmp_path / "slow"
            d4_dir.mkdir()
            d4 = _make_direct(f"http://127.0.0.1:{port}/slow", str(d4_dir))
            with pytest.raises(wd.TransferStalled):
                async with wd.watch(0.25):
                    await d4._fetch_http(d4.uri, "slow.mp4", None)
            assert list(d4_dir.iterdir()) == []
        finally:
            await runner.cleanup()


# ---------------------------------------------------------------------------
# 3. public_http keep-alive connection pooling
# ---------------------------------------------------------------------------


async def test_public_http_reuses_keepalive_connections(monkeypatch):
    conns = [0]
    app = web.Application()

    async def ok(_req):
        return web.Response(text="ok", headers={"Connection": "keep-alive"})

    app.router.add_get("/ping", ok)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    orig_srv = runner._server

    class _CountingServer:
        def __call__(self):
            conns[0] += 1
            return orig_srv()

        def __getattr__(self, name):
            return getattr(orig_srv, name)

    runner._server = _CountingServer()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]

    async def allow_local(u, **_kw):
        return u

    monkeypatch.setattr(public_http, "resolve_and_validate_public_http_url", allow_local)
    monkeypatch.setattr(public_http, "PublicResolver", _LoopbackResolver)
    try:
        for _ in range(5):
            async with public_http.request("GET", f"http://127.0.0.1:{port}/ping", timeout=5) as resp:
                assert await resp.read() == b"ok"
        assert conns[0] == 1
    finally:
        await public_http.close_public_http_session()
        await runner.cleanup()


# ---------------------------------------------------------------------------
# 4. ytdlp_worker hygiene & extractor bounded reads
# ---------------------------------------------------------------------------


def test_ytdlp_worker_content_range_and_read_zero():
    assert ytdlp_worker._parse_content_range_total("bytes 0-0/100") == (0, 0, 100)
    assert ytdlp_worker._parse_content_range_total("bytes 0-100/100") is None
    assert ytdlp_worker._parse_content_range_total("bytes 0-1/" + "9" * 30) is None

    reused = []

    class _FakeResp:
        headers = {}
        status = 200
        reason = "OK"
        will_close = False

        def read(self, _amt=None):
            return b"data"

        def isclosed(self):
            return False

        def close(self):
            return None

    class _FakePool:
        def put(self, key, conn):
            reused.append((key, conn))

    wrapped = ytdlp_worker._make_pooled_response(_FakeResp(), object(), _FakePool(), ("http", "a", 80), "http://a/")
    assert wrapped.read(0) == b""
    assert wrapped._eof is False
    assert wrapped.closed is False
    assert reused == []


def test_extractor_bounded_response_reader_enforces_cap_and_closes():
    from yt_dlp.utils import ExtractorError

    from bot.utils import engine_adapters as ea
    from bot.utils import filehost_extractors as fe

    for mod in (fe, ea):
        closed = [False]

        class _BigResp:
            headers = {}

            def __init__(self):
                self._left = 5 * 1024 * 1024

            def read(self, amt=-1):
                if self._left <= 0:
                    return b""
                take = min(amt if amt and amt > 0 else self._left, self._left)
                self._left -= take
                return b"x" * take

            def close(self):
                closed[0] = True

        reader = mod._BoundedResponseReader(_BigResp(), limit=1024)
        with pytest.raises(ExtractorError, match="limit"):
            reader.read()
        assert closed[0] is True

        # Content-Length header rejection without reading body
        cl_closed = [False]

        class _BigCL:
            headers = {"Content-Length": str(10 * 1024 * 1024)}

            def read(self, _amt=-1):
                raise AssertionError("Should not read body when Content-Length exceeds cap")

            def close(self):
                cl_closed[0] = True

        reader2 = mod._BoundedResponseReader(_BigCL(), limit=1024)
        with pytest.raises(ExtractorError, match="limit"):
            reader2.read()
        assert cl_closed[0] is True

        # Normal small response succeeds
        small = io.BytesIO(b'{"ok":true}')
        small.headers = {"Content-Length": "11"}
        assert mod._BoundedResponseReader(small, limit=1024).read() == b'{"ok":true}'


def test_with_mirrors_host_cooling_down_preserved(monkeypatch):
    cb = hcb.HostCircuitBreaker()
    monkeypatch.setattr(hcb, "mirrors", lambda _: ())
    cb.record("cool.example", "429", retry_after=60)

    async def run():
        with pytest.raises(hcb.HostCoolingDownError, match="Media host cooling down"):
            await hcb.with_mirrors("https://cool.example/v/1", lambda _u: None, registry=cb)

    asyncio.run(run())
    assert cb.cooldown("cool.example") > 0


def test_ytdlp_worker_oserror_not_misreported_as_disk(monkeypatch):
    import errno
    import json
    import sys

    emitted = []
    monkeypatch.setattr(ytdlp_worker, "emit_event", lambda t, p, **_kw: emitted.append((t, p)))
    monkeypatch.setattr(ytdlp_worker, "_install_parent_deferred_merger", lambda: None)
    monkeypatch.setattr(ytdlp_worker, "_make_guarded_cls", lambda *a, **kw: object)
    monkeypatch.setattr(sys, "addaudithook", lambda _fn: None)

    def _raise_reset(*_a, **_kw):
        raise ConnectionResetError(errno.ECONNRESET, "Connection reset by peer")

    monkeypatch.setattr(ytdlp_worker, "_run_download", _raise_reset)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"mode": "download", "url": "https://example.test/v"}) + "\n"))
    with pytest.raises(SystemExit) as exc:
        ytdlp_worker.main()
    assert exc.value.code == 1
    assert emitted[-1][0] == "error"
    assert emitted[-1][1]["code"] == "failed"

    emitted.clear()

    def _raise_enospc(*_a, **_kw):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(ytdlp_worker, "_run_download", _raise_enospc)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"mode": "download", "url": "https://example.test/v"}) + "\n"))
    with pytest.raises(SystemExit) as exc2:
        ytdlp_worker.main()
    assert exc2.value.code == 1
    assert emitted[-1][1]["code"] == "disk"
