"""Offline end-to-end source-access matrix using local HTTP and TLS HTTPS fixtures.

Covers: false login hints, HTTP 403/401/429+Retry-After, expiring public signed URLs,
truncated media + 206 resume + ETag/Last-Modified drift, 2+ bulk links with independent
playlist resolution (`max_items=all` semantics), slow-host fairness, revoked/expired/renewed
authorized sessions, cross-origin redirect header stripping, cancellation cleanup,
Mongo unknown ACK + lossless replay, 12k queue stress, and strict TLS verification.
"""

from __future__ import annotations

import asyncio
import email.utils
import http.server
import resource
import shutil
import socketserver
import ssl
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import aiohttp
import pytest

from bot.utils import (
    host_circuit_breaker as hcb,
    media_registry as mr,
    source_session_manager as ssm,
    ytdlp_utils,
    ytdlp_worker,
)
from bot.web import intake_urls
from bot.workers.auto import transcode_retry as tr
from bot.workers.downloaders import download as _dl_facade, download_direct  # noqa: F401

_FAKE_MP4 = (b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2avc1mp41" + (b"M" * 4096))[:4096]


def _make_self_signed_cert(tmp_path: Path) -> tuple[Path, Path]:
    cert_path = tmp_path / "loopback_cert.pem"
    key_path = tmp_path / "loopback_key.pem"
    openssl = shutil.which("openssl")
    if openssl:
        subprocess.run(
            [
                openssl,
                "req",
                "-x509",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-keyout",
                str(key_path),
                "-out",
                str(cert_path),
                "-days",
                "1",
                "-subj",
                "/CN=127.0.0.1",
                "-addext",
                "subjectAltName=IP:127.0.0.1",
            ],
            check=True,
            capture_output=True,
        )
        return cert_path, key_path
    try:
        import datetime
        import ipaddress

        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.x509.oid import NameOID
    except ImportError:
        pytest.skip("Neither openssl nor cryptography available for loopback TLS test")
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
    now = datetime.datetime.now(datetime.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(hours=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ipaddress.IPv4Address("127.0.0.1"))]),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
    )
    return cert_path, key_path


class _ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def _start_server(handler_cls, *, ssl_ctx: ssl.SSLContext | None = None):
    server = _ThreadedHTTPServer(("127.0.0.1", 0), handler_cls)
    if ssl_ctx is not None:
        server.socket = ssl_ctx.wrap_socket(server.socket, server_side=True)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, port, thread


def _stop_server(server, thread):
    server.shutdown()
    server.server_close()
    thread.join(timeout=2.0)


def _make_direct_downloader(tmp_path: Path, uri: str):
    obj = object.__new__(download_direct.DirectHTTP)
    obj.uri = uri
    obj.dl_folder = str(tmp_path)
    obj.is_cancelled = False
    obj.download_error = None
    obj.content_disposition = ""
    obj.resolved_meta = {}
    obj.queue_id = None
    obj.auth_required_meta = None
    return obj


def _make_netscape_cookies(host: str, *, secure: bool = True, exp_offset: int = 3600) -> bytes:
    exp = int(time.time()) + exp_offset
    sec_col = "TRUE" if secure else "FALSE"
    return f"# Netscape HTTP Cookie File\n{host}\tFALSE\t/\t{sec_col}\t{exp}\tsid\tsynthetic_cookie_value\n".encode("ascii")


def test_loopback_https_tls_fixture_verifies_cert_and_rejects_untrusted(tmp_path):
    cert_path, key_path = _make_self_signed_cert(tmp_path)
    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    server_ctx.load_cert_chain(str(cert_path), str(key_path))

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", str(len(_FAKE_MP4)))
            self.end_headers()
            self.wfile.write(_FAKE_MP4)

        def log_message(self, *args):
            return None

    server, port, thread = _start_server(_Handler, ssl_ctx=server_ctx)
    try:
        trusted_ctx = ssl.create_default_context(cafile=str(cert_path))
        import urllib.request

        with urllib.request.urlopen(f"https://127.0.0.1:{port}/public.mp4", context=trusted_ctx, timeout=5) as resp:
            assert resp.status == 200
            assert resp.read() == _FAKE_MP4

        strict_default = ssl.create_default_context()
        with pytest.raises(Exception):
            urllib.request.urlopen(f"https://127.0.0.1:{port}/public.mp4", context=strict_default, timeout=5)
    finally:
        _stop_server(server, thread)


@pytest.mark.asyncio
async def test_matrix_403_401_429_and_false_login_hint(monkeypatch):
    # Static HTTP 403 must never be marked login-eligible.
    cls_403 = mr.classify_media_error("HTTP 403 Forbidden", http_status=403)
    assert cls_403["category"] == "forbidden"
    rec_403 = {
        "reason": cls_403["summary"],
        "error_category": cls_403["category"],
        "err_type": "DOWNLOAD",
        "job_entry": ["v.mp4", (1, None), ("v", "f", ("yt-dlp", "None"), None, (True, "https://example.test/v"))],
    }
    assert tr.is_login_eligible_for_auth_session(rec_403) is False

    # Explicit HTTP 401 is login-eligible.
    cls_401 = mr.classify_media_error("HTTP 401 Unauthorized", http_status=401)
    assert cls_401["category"] == "auth_required"
    rec_401 = {**rec_403, "reason": cls_401["summary"], "error_category": cls_401["category"]}
    assert tr.is_login_eligible_for_auth_session(rec_401) is True

    # HTTP 429 Retry-After supports integer seconds and HTTP-date without exceeding cap.
    assert hcb.parse_retry_after({"Retry-After": "15"}) == 15.0
    http_date = email.utils.formatdate(time.time() + 20.0, usegmt=True)
    parsed_date = hcb.parse_retry_after({"retry-after": http_date})
    assert parsed_date is not None and 10.0 <= parsed_date <= 25.0

    # Generic 410 is never retried as an expired token.
    assert ytdlp_utils._is_retryable_token_error({"code": "failed", "message": "HTTP Error 410: Gone"}) is False


@pytest.mark.asyncio
async def test_matrix_expiring_public_signed_url_refreshes_cleanly(tmp_path, monkeypatch):
    class _SignedHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/page":
                body = b'{"media":"http://127.0.0.1:%d/video.mp4?exp=9999999999"}' % self.server.server_address[1]
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if "exp=0" in self.path:
                body = b"Signature expired"
                self.send_response(403)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", str(len(_FAKE_MP4)))
            self.end_headers()
            self.wfile.write(_FAKE_MP4)

        def log_message(self, *args):
            return None

    server, port, thread = _start_server(_SignedHandler)
    try:
        async def _allow(url, **kw):
            return url

        async def _session():
            return aiohttp.ClientSession()

        monkeypatch.setattr("bot.web.intake.resolve_and_validate_public_http_url", _allow)
        async with aiohttp.ClientSession() as sess:
            monkeypatch.setattr("bot.utils.http_pool.get_http_session", lambda: _async_val(sess))
            dl_exp = _make_direct_downloader(tmp_path, f"http://127.0.0.1:{port}/video.mp4?exp=0")
            with pytest.raises((aiohttp.ClientResponseError, RuntimeError)) as exc_info:
                await dl_exp._fetch_http(dl_exp.uri, "expired.mp4", None)
            assert getattr(exc_info.value, "status", None) == 403

            # Re-extract fresh public signed URL from original public page and succeed without cookies.
            async with sess.get(f"http://127.0.0.1:{port}/page") as page_resp:
                refreshed = (await page_resp.json())["media"]
            dl_ok = _make_direct_downloader(tmp_path, refreshed)
            res = await dl_ok._fetch_http(dl_ok.uri, "fresh.mp4", None)
            assert res.is_complete is True
            assert (tmp_path / "fresh.mp4").read_bytes() == _FAKE_MP4
    finally:
        _stop_server(server, thread)


@pytest.mark.asyncio
async def test_matrix_truncated_206_resume_and_etag_drift(tmp_path, monkeypatch):
    state = {"mode": "good_resume"}

    class _RangeHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            rng = self.headers.get("Range")
            if not rng:
                # Deliberately truncate halfway through a 200 OK identity body.
                self.send_response(200)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("ETag", '"v1"')
                self.send_header("Content-Length", str(len(_FAKE_MP4)))
                self.end_headers()
                self.wfile.write(_FAKE_MP4[:1024])
                self.wfile.flush()
                time.sleep(0.05)
                self.close_connection = True
                return
            if state["mode"] == "etag_drift":
                part = _FAKE_MP4[1024:]
                self.send_response(206)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("ETag", '"v2-changed"')
                self.send_header("Content-Range", f"bytes 1024-{len(_FAKE_MP4) - 1}/{len(_FAKE_MP4)}")
                self.send_header("Content-Length", str(len(part)))
                self.end_headers()
                self.wfile.write(part)
                return
            part = _FAKE_MP4[1024:]
            self.send_response(206)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("ETag", '"v1"')
            self.send_header("Content-Range", f"bytes 1024-{len(_FAKE_MP4) - 1}/{len(_FAKE_MP4)}")
            self.send_header("Content-Length", str(len(part)))
            self.end_headers()
            self.wfile.write(part)

        def log_message(self, *args):
            return None

    server, port, thread = _start_server(_RangeHandler)
    try:
        async def _allow(url, **kw):
            return url

        monkeypatch.setattr("bot.web.intake.resolve_and_validate_public_http_url", _allow)
        async with aiohttp.ClientSession() as sess:
            monkeypatch.setattr("bot.utils.http_pool.get_http_session", lambda: _async_val(sess))
            dl_ok = _make_direct_downloader(tmp_path, f"http://127.0.0.1:{port}/video.mp4")
            res = await dl_ok._fetch_http(dl_ok.uri, "resumed.mp4", None)
            assert res.is_complete is True
            assert (tmp_path / "resumed.mp4").read_bytes() == _FAKE_MP4

            state["mode"] = "etag_drift"
            dl_drift = _make_direct_downloader(tmp_path, f"http://127.0.0.1:{port}/video.mp4")
            with pytest.raises((aiohttp.ClientPayloadError, aiohttp.ServerDisconnectedError, RuntimeError)):
                await dl_drift._fetch_http(dl_drift.uri, "drift.mp4", None)
            assert not (tmp_path / "drift.mp4").exists()
    finally:
        _stop_server(server, thread)


@pytest.mark.asyncio
async def test_matrix_cross_origin_redirect_strips_sensitive_headers(tmp_path, monkeypatch):
    seen_target_headers: dict[str, str] = {}

    class _TargetHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen_target_headers.update({k.lower(): v for k, v in self.headers.items()})
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", str(len(_FAKE_MP4)))
            self.end_headers()
            self.wfile.write(_FAKE_MP4)

        def log_message(self, *args):
            return None

    target_srv, target_port, target_thr = _start_server(_TargetHandler)

    class _RedirectHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{target_port}/clip.mp4")
            self.end_headers()

        def log_message(self, *args):
            return None

    redir_srv, redir_port, redir_thr = _start_server(_RedirectHandler)
    try:
        cleaned = ytdlp_worker._strip_public_cross_origin_headers(
            {
                "Cookie": "sid=secret",
                "Authorization": "Bearer secret",
                "Referer": "https://origin-a.example/page",
                "Origin": "https://origin-a.example",
                "Accept-Language": "en-US",
            }
        )
        assert cleaned == {"Accept-Language": "en-US"}

        async def _allow(url, **kw):
            return url

        monkeypatch.setattr("bot.web.intake.resolve_and_validate_public_http_url", _allow)
        monkeypatch.setattr(
            mr,
            "get_host_policy",
            lambda url: SimpleNamespace(
                stall_timeout_s=15.0,
                range_connections=1,
                throttle_backoff_s=0.1,
                referer="https://origin-a.example/page",
                origin="https://origin-a.example",
            ),
        )
        async with aiohttp.ClientSession() as sess:
            monkeypatch.setattr("bot.utils.http_pool.get_http_session", lambda: _async_val(sess))
            dl = _make_direct_downloader(tmp_path, f"http://127.0.0.1:{redir_port}/start")
            res = await dl._fetch_http(dl.uri, "redir.mp4", None)
            assert res.is_complete is True
            assert "referer" not in seen_target_headers
            assert "origin" not in seen_target_headers
            assert "cookie" not in seen_target_headers
            assert "authorization" not in seen_target_headers
    finally:
        _stop_server(redir_srv, redir_thr)
        _stop_server(target_srv, target_thr)


@pytest.mark.asyncio
async def test_matrix_bulk_links_independent_playlist_resolution(monkeypatch):
    from bot.config import _bot

    monkeypatch.setattr(_bot, "queue", {})
    monkeypatch.setattr(_bot, "queue_meta", {})
    monkeypatch.setattr(_bot, "queue_version", 1)
    monkeypatch.setattr(intake_urls.facade, "resolve_and_validate_public_http_url", lambda u, **kw: _async_val(u))
    monkeypatch.setattr(intake_urls.facade, "_history_dedup_inputs", lambda: ({}, ()))
    monkeypatch.setattr(
        intake_urls.facade,
        "detect_url_intake_mode",
        lambda u, **kw: _async_val(
            {
                "yt": True,
                "quality": "720",
                "mode": "collection" if "playlist" in u else "single",
                "reason": "matched",
            }
        ),
    )

    async def _fake_extract(url, max_items=None, **kw):
        assert max_items is None or max_items >= 2
        return {
            "kind": "playlist",
            "title": "Demo List",
            "items": [
                {"url": "https://example.test/video/1", "title": "One", "id": "1", "extractor": "example"},
                {"url": "https://example.test/video/1", "title": "One Dup", "id": "1", "extractor": "example"},
                {"url": "https://example.test/video/2", "title": "Two", "id": "2", "extractor": "example"},
            ],
        }

    monkeypatch.setattr(ytdlp_utils, "extract_collection", _fake_extract)
    monkeypatch.setattr(
        ytdlp_utils,
        "looks_like_collection_url",
        lambda u: "playlist" in u,
    )
    saved = []
    async def _save_ok():
        saved.append(True)
        return True

    res = await intake_urls.enqueue_bulk_urls(
        {
            "urls": [
                "https://example.test/single/99",
                "https://example.test/playlist/alpha",
            ],
            "expand_collections": True,
        },
        identity_fn=lambda qid: str(qid),
        save_fn=_save_ok,
    )
    assert res["ok"] is True
    assert res["enqueued"] == 3
    assert res["collections_expanded"] == 1
    assert res["duplicates_skipped"] >= 1


@pytest.mark.asyncio
async def test_matrix_slow_host_fairness_does_not_starve_healthy_host():
    reg = hcb.HostCircuitBreaker()

    class _RateErr(Exception):
        status = 429
        headers = {"Retry-After": "30"}

    async def _fail_slow(url):
        raise _RateErr("slow host rate limited")

    async def _ok_healthy(url):
        return f"ok:{url}"

    with pytest.raises(_RateErr):
        await hcb.with_mirrors("https://slow.example.test/v1", _fail_slow, registry=reg)
    assert reg.cooldown("slow.example.test") > 0.0

    # Healthy host remains immediately eligible without waiting on slow host cooldown.
    t0 = time.monotonic()
    result = await hcb.with_mirrors("https://healthy.example.test/v1", _ok_healthy, registry=reg)
    elapsed_ms = (time.monotonic() - t0) * 1000.0
    assert result == "ok:https://healthy.example.test/v1"
    assert elapsed_ms < 250.0


def test_matrix_authorized_session_lifecycle_revoked_expired_renewed(monkeypatch):
    origin = "https://auth.example.com"
    monkeypatch.setenv("AUTHORIZED_SOURCE_ENABLED", "1")
    monkeypatch.setattr(
        ssm,
        "configured_allowlist",
        lambda: frozenset({(origin, ssm.SUPPORTED_METHOD)}),
    )
    monkeypatch.setattr(
        ssm,
        "is_method_allowlisted",
        lambda o, m: o == origin and m == ssm.SUPPORTED_METHOD,
    )
    mgr = ssm.SourceSessionStore(max_sessions=4)
    now_w = time.time()
    now_m = time.monotonic()

    # Disabled / non-allowlisted origin fails closed.
    with pytest.raises(ssm.SourceSessionError):
        mgr.create_session(
            origin="https://unconfigured.example.com",
            cookie_export=_make_netscape_cookies("unconfigured.example.com"),
            job_id="job-0001",
            now_wall=now_w,
            now_mono=now_m,
        )

    # Create active lease for allowlisted exact origin.
    created = mgr.create_session(
        origin=origin,
        cookie_export=_make_netscape_cookies("auth.example.com"),
        ttl_seconds=600,
        job_id="job-0002",
        now_wall=now_w,
        now_mono=now_m,
    )
    sid = created["session_id"]

    # Renew replaces profile cleanly.
    renewed = mgr.renew_session(
        sid,
        cookie_export=_make_netscape_cookies("auth.example.com"),
        ttl_seconds=900,
        now_wall=now_w + 10.0,
        now_mono=now_m + 10.0,
    )
    assert renewed["session_id"] != sid
    assert renewed["status"] == ssm.STATUS_AUTHORIZED

    # Expired lease fails closed when checked out.
    with pytest.raises(ssm.SourceSessionError):
        mgr.checkout_for_queue_job(
            ("q", 2),
            f"{origin}/video",
            auth_required=True,
            expected_origin=origin,
            expected_method=ssm.SUPPORTED_METHOD,
            expected_job_id="job-0002",
            now_wall=now_w + 1200.0,
            now_mono=now_m + 1200.0,
        )

    # Revoked lease stays sticky and rejects subsequent checkout.
    created2 = mgr.create_session(
        origin=origin,
        cookie_export=_make_netscape_cookies("auth.example.com"),
        ttl_seconds=600,
        job_id="job-0003",
        now_wall=now_w,
        now_mono=now_m,
    )
    mgr.revoke(created2["session_id"])
    with pytest.raises(ssm.SourceSessionError):
        mgr.checkout_for_queue_job(
            ("q", 3),
            f"{origin}/video",
            auth_required=True,
            expected_origin=origin,
            expected_method=ssm.SUPPORTED_METHOD,
            expected_job_id="job-0003",
            now_wall=now_w + 1.0,
            now_mono=now_m + 1.0,
        )


@pytest.mark.asyncio
async def test_matrix_cancellation_cleans_up_temp_file(tmp_path, monkeypatch):
    started = threading.Event()

    class _StallHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", str(10 << 20))
            self.end_headers()
            self.wfile.write(_FAKE_MP4[:512])
            self.wfile.flush()
            started.set()
            time.sleep(5.0)

        def log_message(self, *args):
            return None

    server, port, thread = _start_server(_StallHandler)
    try:
        async def _allow(url, **kw):
            return url

        monkeypatch.setattr("bot.web.intake.resolve_and_validate_public_http_url", _allow)
        async with aiohttp.ClientSession() as sess:
            monkeypatch.setattr("bot.utils.http_pool.get_http_session", lambda: _async_val(sess))
            dl = _make_direct_downloader(tmp_path, f"http://127.0.0.1:{port}/slow.mp4")
            task = asyncio.create_task(dl._fetch_http(dl.uri, "cancel.mp4", None))
            await asyncio.to_thread(started.wait, 2.0)
            dl.is_cancelled = True
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert not (tmp_path / "cancel.mp4").exists()
            assert not (tmp_path / "cancel.mp4.part").exists()
    finally:
        _stop_server(server, thread)


@pytest.mark.asyncio
async def test_matrix_mongo_unknown_ack_preserves_record_and_queue_entry(monkeypatch):
    from bot.config import _bot
    from bot.utils import db_utils, quarantine_utils
    from bot.workers.auto import transcode as tc

    q_item = ["clip.mp4", (1, None), ("v", "f", ("yt-dlp", "None"), None, (True, "https://example.test/clip"))]
    qid = ("1", "clip")
    monkeypatch.setattr(_bot, "queue", {qid: q_item})
    monkeypatch.setattr(_bot, "queue_meta", {qid: {}})
    monkeypatch.setattr(_bot, "failed_jobs", [])
    monkeypatch.setattr(tc, "entime", SimpleNamespace(ind_pause=False, pause_indefinitely=lambda: None))
    monkeypatch.setattr(quarantine_utils, "record", lambda item: False)
    monkeypatch.setattr(db_utils, "database", True)
    monkeypatch.setattr(db_utils, "buffered_config_write", lambda mirrors, fn, *a, **kw: (mirrors.append(([{"q": 1}], "failed_jobs")), fn(*a, **kw))[1])
    monkeypatch.setattr(db_utils, "schedule_mongo_mirror", lambda data, db: 7)

    async def _unconfirmed_acks(pending, timeout=None):
        return False, list(pending.keys())

    paused = []
    monkeypatch.setattr(
        tc,
        "entime",
        SimpleNamespace(ind_pause=False, pause_indefinitely=lambda: paused.append(True)),
    )
    monkeypatch.setattr(db_utils, "await_mongo_mirror_acks", _unconfirmed_acks)
    with (
        patch.object(tc, "_record_failed_job", tr._record_failed_job),
        pytest.raises(tr.FailedRecordPersistenceError, match="unconfirmed"),
    ):
        await tr.record_failure(qid, "clip.mp4", "HTTP Error 429", job_val=q_item, err_type="DOWNLOAD")

    # Queue entry remains intact until durable ACK succeeds, acquisition pauses, and failure record is preserved.
    assert paused == [True]
    assert qid in _bot.queue
    assert len(_bot.failed_jobs) == 1
    assert _bot.failed_jobs[0]["queue_id"] == qid


def test_matrix_12k_queue_stress_bounded_latency_and_rss():
    queue = {}
    queue_meta = {}
    for i in range(12_000):
        qid = (1000 + (i % 50), i)
        queue[qid] = [f"video_{i}.mp4", (1, None), ("v", "f", ("yt-dlp", "None"), None, (True, f"https://cdn-{i % 8}.example.test/v/{i}"))]
        queue_meta[qid] = {"source_url": f"https://cdn-{i % 8}.example.test/v/{i}", "canonical_id": f"ex:{i}"}

    rss_before_kb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    t0 = time.perf_counter()
    keys = ytdlp_utils.collect_existing_dedup_keys(queue, queue_meta)
    elapsed_s = time.perf_counter() - t0
    rss_after_kb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    rss_delta_mb = max(0.0, (rss_after_kb - rss_before_kb) / 1024.0)

    assert len(keys) >= 12_000
    assert elapsed_s < 5.0
    assert rss_delta_mb < 64.0


async def _async_val(val):
    return val
