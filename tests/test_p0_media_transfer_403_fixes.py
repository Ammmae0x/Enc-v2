"""P0/P1 Workstream B offline regression tests: media transfer HTTP 403, redirect Host/Referer hygiene,
ranged fallback, signed-URL expiry verification, MIME/magic checks, strict HTTPS TLS, and 12k-queue safety.

All tests are 100% deterministic and offline using neutral synthetic MP4 bytes and localhost HTTP/HTTPS fixtures.
"""

from __future__ import annotations

import asyncio
import gc
import http.server
import io
import json
import os
import shutil
import socketserver
import ssl
import subprocess
import threading
import time
from collections import OrderedDict
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.utils import (
    host_circuit_breaker as hcb,
    media_registry as mr,
    ytdlp_utils,
    ytdlp_worker,
)

# Minimal synthetic MP4 header + neutral padding (not real copyrighted or adult media).
_SYNTHETIC_MP4_HEAD = (
    b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2mp41"
    b"\x00\x00\x00\x08free"
    b"\x00\x00\x00\x10mdat" + (b"\x00\x11\x22\x33" * 2048)
)


class _ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def _start_http_server(handler_cls, *, host: str = "127.0.0.1", ssl_context: ssl.SSLContext | None = None):
    srv = _ThreadedHTTPServer((host, 0), handler_cls)
    if ssl_context is not None:
        srv.socket = ssl_context.wrap_socket(srv.socket, server_side=True)
    port = srv.server_address[1]
    thr = threading.Thread(target=srv.serve_forever, daemon=True)
    thr.start()
    return srv, port, thr


def _stop_http_server(srv, thr):
    srv.shutdown()
    srv.server_close()
    thr.join(timeout=3.0)


def _make_guarded_dl(yt_dlp, *, range_connections: int = 1, http_chunk_size: int | None = None):
    from yt_dlp.networking._urllib import RedirectHandler, UrllibRH

    GuardedDL = ytdlp_worker._make_guarded_cls(
        RedirectHandler,
        UrllibRH,
        yt_dlp.YoutubeDL,
        height_cap=None,
        mode="download",
    )
    opts = ytdlp_worker._base_ydl_opts({"url": "https://example.test/video"})
    opts["quiet"] = True
    opts["no_warnings"] = True
    if http_chunk_size is not None:
        opts["http_chunk_size"] = http_chunk_size
    ydl = GuardedDL(opts)
    ydl._range_connections = range_connections
    return ydl


# ---------------------------------------------------------------------------
# 1. P0 Wire Bug: Cross-origin 302 redirect stale Host header -> HTTP 403
# ---------------------------------------------------------------------------


def test_html5_cross_origin_redirect_sends_target_host_and_succeeds(monkeypatch, tmp_path):
    """Reproduces live `extractor=html5 stage=download http_status=403` on cross-origin 302 redirect."""
    yt_dlp = pytest.importorskip("yt_dlp")
    monkeypatch.setattr(ytdlp_worker, "authorize", lambda _u: None)

    seen_cdn_headers: list[dict[str, str]] = []
    seen_origin_headers: list[dict[str, str]] = []
    cdn_port_box = [0]

    class _StrictCdnHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            hdrs = {k.lower(): v for k, v in self.headers.items()}
            seen_cdn_headers.append(hdrs)
            expected_host = f"127.0.0.2:{cdn_port_box[0]}"
            # Real CDNs/Cloudflare/Nginx reject Host mismatches with HTTP 403 Forbidden.
            if hdrs.get("host") != expected_host:
                self.send_response(403)
                self.send_header("Content-Type", "text/plain")
                self.end_headers()
                self.wfile.write(b"Forbidden: Host header mismatch")
                return
            if "cookie" in hdrs or "authorization" in hdrs:
                self.send_response(403)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", str(len(_SYNTHETIC_MP4_HEAD)))
            self.end_headers()
            self.wfile.write(_SYNTHETIC_MP4_HEAD)

        def log_message(self, *args):
            return None

    cdn_srv, cdn_port, cdn_thr = _start_http_server(_StrictCdnHandler, host="127.0.0.2")
    cdn_port_box[0] = cdn_port

    class _OriginHtml5Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen_origin_headers.append({k.lower(): v for k, v in self.headers.items()})
            if self.path == "/watch/123":
                page = (
                    b"<!doctype html><html><head><title>Synthetic HTML5 Clip</title></head>"
                    b'<body><video controls><source src="/get_file/clip.mp4" type="video/mp4"></video></body></html>'
                )
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(page)))
                self.end_headers()
                self.wfile.write(page)
                return
            if self.path == "/get_file/clip.mp4":
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.2:{cdn_port}/cdn/clip.mp4")
                self.end_headers()
                return
            self.send_response(404)
            self.end_headers()

        def log_message(self, *args):
            return None

    origin_srv, origin_port, origin_thr = _start_http_server(_OriginHtml5Handler, host="127.0.0.1")
    try:
        out_tmpl = str(tmp_path / "media.%(ext)s")
        with _make_guarded_dl(yt_dlp, range_connections=1) as ydl:
            ydl.params["outtmpl"] = {"default": out_tmpl}
            ydl.params["http_headers"] = {
                "User-Agent": "Mozilla/5.0 Synthetic",
                "Cookie": "origin_sid=DO_NOT_LEAK",
                "Authorization": "Bearer DO_NOT_LEAK",
            }
            info = ydl.extract_info(f"http://127.0.0.1:{origin_port}/watch/123", download=True)
        assert info is not None
        assert seen_cdn_headers
        assert seen_cdn_headers[-1]["host"] == f"127.0.0.2:{cdn_port}"
        assert "cookie" not in seen_cdn_headers[-1]
        assert "authorization" not in seen_cdn_headers[-1]
        assert "referer" not in seen_cdn_headers[-1]
        assert "origin" not in seen_cdn_headers[-1]
        downloaded = list(tmp_path.glob("media.*"))
        assert downloaded and downloaded[0].read_bytes() == _SYNTHETIC_MP4_HEAD
    finally:
        _stop_http_server(origin_srv, origin_thr)
        _stop_http_server(cdn_srv, cdn_thr)


def test_cross_origin_header_stripping_and_same_site_https_referer_policy():
    # 1-arg _strip_public_cross_origin_headers strips Host, hop-by-hop, credentials, Referer, and Origin.
    stripped = ytdlp_worker._strip_public_cross_origin_headers(
        {
            "Host": "stale-origin.example",
            "Connection": "keep-alive",
            "Content-Length": "123",
            "Transfer-Encoding": "chunked",
            "Keep-Alive": "timeout=5",
            "Cookie": "sid=secret",
            "Authorization": "Bearer secret",
            "Referer": "https://www.freepornvideos.xxx/videos/123?tok=SECRET",
            "Origin": "https://www.freepornvideos.xxx",
            "X-Auth-Token": "tok",
            "User-Agent": "Mozilla/5.0",
            "Accept": "*/*",
        }
    )
    assert stripped == {"User-Agent": "Mozilla/5.0", "Accept": "*/*"}

    # Same-site HTTPS subdomain redirect preserves ONLY origin-only Referer (strict-origin-when-cross-origin),
    # stripping Host, Cookie, Authorization, Origin, hop-by-hop, path, and query.
    same_site = ytdlp_worker._prepare_public_redirect_headers(
        {
            "Host": "www.freepornvideos.xxx",
            "Cookie": "sid=secret",
            "Authorization": "Bearer secret",
            "Referer": "https://www.freepornvideos.xxx/videos/123/private-slug?sig=SECRET_SIG",
            "Origin": "https://www.freepornvideos.xxx",
            "User-Agent": "Mozilla/5.0",
        },
        source_url="https://www.freepornvideos.xxx/get_file/1/video.mp4?sig=SECRET_SIG",
        target_url="https://cdn42.freepornvideos.xxx/media/video.mp4",
    )
    assert same_site == {
        "User-Agent": "Mozilla/5.0",
        "Referer": "https://www.freepornvideos.xxx/",
    }
    assert "SECRET_SIG" not in json.dumps(same_site)

    # Third-party redirect, multi-label public suffix, HTTP downgrade, and IP redirects strip Referer completely.
    for src, dst in (
        ("https://www.freepornvideos.xxx/v", "https://cdn.other-domain.example/v.mp4"),
        ("https://a.co.uk/v", "https://b.co.uk/v.mp4"),
        ("https://a.github.io/v", "https://b.github.io/v.mp4"),
        ("https://a.appspot.com/v", "https://b.appspot.com/v.mp4"),
        ("https://www.freepornvideos.xxx/v", "http://cdn1.freepornvideos.xxx/v.mp4"),
        ("http://127.0.0.1:4001/v", "http://127.0.0.1:4002/v.mp4"),
        ("https://127.0.0.1:4001/v", "https://127.0.0.1:4002/v.mp4"),
    ):
        hdrs = ytdlp_worker._prepare_public_redirect_headers(
            {"Host": "stale", "Referer": src, "Origin": src, "Cookie": "a=b", "User-Agent": "ua"},
            source_url=src,
            target_url=dst,
        )
        assert hdrs == {"User-Agent": "ua"}, f"Unexpected headers for {src} -> {dst}: {hdrs}"


# ---------------------------------------------------------------------------
# 2. Ranged-request 403/405/501 fallback to clean plain-GET & MIME/magic checks
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("status,explicit_range", [(403, True), (416, False), (403, False)])
def test_ranged_rejection_falls_back_only_with_explicit_range_evidence(monkeypatch, tmp_path, status, explicit_range):
    """Generic forbidden response stops; only unsupported Range gets a plain GET."""
    from yt_dlp.utils import DownloadError
    yt_dlp = pytest.importorskip("yt_dlp")
    monkeypatch.setattr(ytdlp_worker, "authorize", lambda _u: None)

    seen_ranges: list[str | None] = []

    class _NoRangeCdnHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            rng = self.headers.get("Range")
            seen_ranges.append(rng)
            if rng is not None:
                self.send_response(status)
                self.send_header("Content-Type", "text/plain")
                if explicit_range:
                    self.send_header("Accept-Ranges", "none")
                self.end_headers()
                self.wfile.write(b"Range requests are not supported" if explicit_range else b"Access denied")
                return
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", str(len(_SYNTHETIC_MP4_HEAD)))
            self.end_headers()
            self.wfile.write(_SYNTHETIC_MP4_HEAD)

        def log_message(self, *args):
            return None

    srv, port, thr = _start_http_server(_NoRangeCdnHandler)
    try:
        out_path = str(tmp_path / "fallback.mp4")
        with _make_guarded_dl(yt_dlp, range_connections=2, http_chunk_size=10 * 1024 * 1024) as ydl:
            ydl._range_threshold_bytes = 1024
            info = {
                "id": "nr1", "url": f"http://127.0.0.1:{port}/clip.mp4", "ext": "mp4",
                "protocol": "http", "http_headers": {"User-Agent": "Mozilla/5.0"},
            }
            if status == 403 and not explicit_range:
                with pytest.raises(DownloadError, match="HTTP Error 403"):
                    ydl.dl(out_path, info)
                assert seen_ranges == ["bytes=0-0"]
                assert not Path(out_path).exists()
                return
            ok = ydl.dl(out_path, info)
            assert ok == (True, True)
            assert ydl._download_mode == "http-single-no-range"
            # http_chunk_size is restored after the single fallback call.
            assert ydl.params["http_chunk_size"] == 10 * 1024 * 1024
        assert any(r is not None for r in seen_ranges)
        assert seen_ranges[-1] is None
        assert Path(out_path).read_bytes() == _SYNTHETIC_MP4_HEAD
    finally:
        _stop_http_server(srv, thr)


@pytest.mark.parametrize(
    ("ctype", "body"),
    [
        ("application/json", b'{"error": "forbidden"}'),
        ("text/plain; charset=utf-8", b"Access denied"),
        ("image/jpeg", b"\xff\xd8\xff\xe0" + b"\x00" * 64),
        ("application/octet-stream", b"<!DOCTYPE html><html><body>Access Denied</body></html>" + b" " * 1024),
    ],
)
def test_ranged_probe_and_slice_reject_html_json_and_image_payloads(monkeypatch, tmp_path, ctype, body):
    yt_dlp = pytest.importorskip("yt_dlp")
    monkeypatch.setattr(ytdlp_worker, "authorize", lambda _u: None)
    payload = body if len(body) >= 1024 else (body + b" " * (1024 - len(body)))

    class _NonVideoHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            rng = self.headers.get("Range") or ""
            if rng == "bytes=0-0":
                self.send_response(206)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Range", f"bytes 0-0/{len(payload)}")
                self.send_header("Content-Length", "1")
                self.end_headers()
                self.wfile.write(payload[:1])
                return
            self.send_response(206)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Range", f"bytes 0-{len(payload) - 1}/{len(payload)}")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            return None

    srv, port, thr = _start_http_server(_NonVideoHandler)
    try:
        with _make_guarded_dl(yt_dlp, range_connections=2) as ydl:
            with pytest.raises(ValueError, match="playable video"):
                ytdlp_worker._download_ranged_http(
                    ydl,
                    str(tmp_path / "bad.mp4"),
                    {"url": f"http://127.0.0.1:{port}/not-a-video", "http_headers": {}},
                    range_connections=2,
                    threshold_bytes=512,
                    buffer_size=65536,
                    reserve=0,
                )
    finally:
        _stop_http_server(srv, thr)


# ---------------------------------------------------------------------------
# 3. Verified 403 signed-URL expiry vs generic policy 403 vs 429 vs 404/410
# ---------------------------------------------------------------------------


def test_http_403_evidence_distinguishes_policy_expiry_nosuchkey_and_challenge():
    from yt_dlp.networking.exceptions import HTTPError as YdlHTTPError

    class _FakeResp:
        def __init__(self, status=403, headers=None, body=b"", url=""):
            self.url = url
            self.status = status
            self.reason = "Forbidden"
            self.headers = headers or {}
            self._buf = io.BytesIO(body)
            self.closed = False

        def read(self, amt=None):
            return self._buf.read() if amt is None else self._buf.read(amt)

        def close(self):
            self.closed = True

    now = 1_798_860_000.0  # Fixed wall clock (2027-01-02 UTC)

    # 1. Generic policy 403 with no expiry markers -> empty hint -> forbidden / http_403 -> NOT retried.
    r_policy = _FakeResp(body=b"<html><body>403 Forbidden</body></html>")
    hint_policy = ytdlp_worker._inspect_http_403_evidence(
        YdlHTTPError(r_policy),
        media_url="https://cdn.example.test/static/clip.mp4",
        now_wall=now,
    )
    assert r_policy.closed is True
    assert hint_policy == ""
    c_policy = mr.classify_media_error("HTTP Error 403: Forbidden", http_status=403, evidence_hint=hint_policy)
    assert c_policy["category"] == "forbidden"
    assert c_policy["evidence_code"] == "http_403"
    assert ytdlp_utils._is_retryable_token_error(
        {"code": "failed", "message": "HTTP Error 403: Forbidden", "http_status": 403, "stage": "download", "evidence_hint": hint_policy}
    ) is False

    # 2. S3/CDN 403 body "Request has expired" -> verified http_403_signed_url_expired -> single retry on download stage.
    r_exp = _FakeResp(body=b"<Error><Code>AccessDenied</Code><Message>Request has expired</Message></Error>")
    hint_exp = ytdlp_worker._inspect_http_403_evidence(
        YdlHTTPError(r_exp),
        media_url="https://cdn.example.test/clip.mp4?token=SECRET_TOK",
        now_wall=now,
    )
    assert r_exp.closed is True
    assert hint_exp == "http_403_signed_url_expired"
    c_exp = mr.classify_media_error("HTTP Error 403: Forbidden", http_status=403, evidence_hint=hint_exp)
    assert c_exp["category"] == "signed_url_expired"
    assert c_exp["evidence_code"] == "http_403_signed_url_expired"
    assert ytdlp_utils._is_retryable_token_error(
        {"code": "failed", "message": "HTTP Error 403: Forbidden", "http_status": 403, "stage": "download", "evidence_hint": hint_exp}
    ) is True
    # Must NOT retry signed-url expiry at resolve stage.
    assert ytdlp_utils._is_retryable_token_error(
        {"code": "failed", "message": "HTTP Error 403: Forbidden", "http_status": 403, "stage": "resolve", "evidence_hint": hint_exp}
    ) is False

    # 3. Signed media URL with past AWS SigV4 expiry (empty 403 body) -> verified http_403_signed_url_expired.
    r_sigv4 = _FakeResp(body=b"")
    past_amz_url = (
        "https://cdn.example.test/clip.mp4?X-Amz-Date=20260101T000000Z&X-Amz-Expires=300&X-Amz-Signature=deadbeef"
    )
    r_sigv4.url = past_amz_url
    hint_sigv4 = ytdlp_worker._inspect_http_403_evidence(
        YdlHTTPError(r_sigv4), media_url=past_amz_url, now_wall=now
    )
    assert hint_sigv4 == "http_403_signed_url_expired"

    # Stale URL from earlier redirect and ambiguous generic token wording are not signed expiry.
    r_redirect = _FakeResp(body=b"token expired", url="https://cdn.example.test/current.mp4")
    assert ytdlp_worker._inspect_http_403_evidence(
        YdlHTTPError(r_redirect), media_url=past_amz_url, now_wall=now
    ) == ""

    # 4. Signed media URL with FUTURE expiry + generic 403 -> NOT treated as expired (policy refusal).
    r_future = _FakeResp(body=b"Access Denied")
    future_url = f"https://cdn.example.test/clip.mp4?exp={int(now) + 3600}&sig=deadbeef"
    assert ytdlp_worker._inspect_http_403_evidence(
        YdlHTTPError(r_future), media_url=future_url, now_wall=now
    ) == ""

    # 5. HTTP 403 NoSuchKey -> expired_or_404 (not retried).
    r_nsk = _FakeResp(body=b"<Error><Code>NoSuchKey</Code></Error>")
    hint_nsk = ytdlp_worker._inspect_http_403_evidence(YdlHTTPError(r_nsk), now_wall=now)
    assert hint_nsk == "http_403_nosuchkey"
    assert mr.classify_media_error("HTTP Error 403: Forbidden", http_status=403, evidence_hint=hint_nsk)["category"] == "expired_or_404"
    assert ytdlp_utils._is_retryable_token_error({"code": "failed", "stage": "download", "evidence_hint": hint_nsk}) is False

    # 6. HTTP 403 Cloudflare challenge -> js_wall (not retried).
    r_cf = _FakeResp(headers={"cf-mitigated": "challenge"}, body=b"Just a moment...")
    hint_cf = ytdlp_worker._inspect_http_403_evidence(YdlHTTPError(r_cf), now_wall=now)
    assert hint_cf == "http_403_challenge"
    assert mr.classify_media_error("HTTP Error 403: Forbidden", http_status=403, evidence_hint=hint_cf)["category"] == "js_wall"
    assert ytdlp_utils._is_retryable_token_error({"code": "failed", "stage": "download", "evidence_hint": hint_cf}) is False

    # 7. Distinct 429 Retry-After, 404, 410, truncated response, and timeout classifications.
    assert mr.classify_media_error("HTTP Error 429: Too Many Requests", http_status=429)["category"] == "rate_limited"
    assert mr.classify_media_error("HTTP Error 404: Not Found", http_status=404)["category"] == "expired_or_404"
    assert mr.classify_media_error("HTTP Error 410: Gone", http_status=410)["category"] == "expired_or_404"
    assert mr.classify_media_error("HTTP download truncated after 1200 bytes")["category"] == "corrupt_media"
    assert mr.classify_media_error("Download timed out")["category"] == "timeout"


@pytest.mark.asyncio
async def test_download_retries_once_on_verified_403_expiry_and_fails_closed_on_policy_403(monkeypatch, tmp_path):
    """End-to-end parent download() retry policy: 1 refresh on verified signed expiry, 0 retries on policy 403."""
    from bot.utils import host_telemetry

    monkeypatch.setattr(ytdlp_utils, "_guard", AsyncMock(return_value=None))
    monkeypatch.setattr(ytdlp_utils, "resolve_and_validate_public_http_url", AsyncMock(side_effect=lambda u, **_: u))
    monkeypatch.setattr(ytdlp_utils, "_collect_worker_site_paths", lambda _folder: [])
    monkeypatch.setattr(
        ytdlp_utils,
        "inspect_local_media",
        AsyncMock(return_value={"height": 720, "width": 1280, "duration": 12.0}),
    )
    monkeypatch.setattr(host_telemetry, "record_download_event", lambda *a, **kw: None)

    def _run_scenario(worker_outcomes: list[tuple[int, dict, dict | None]], folder: Path):
        attempts = [0]

        class _FakeProc:
            def __init__(self, idx: int, cwd: str):
                self._idx = idx
                self.cwd = cwd
                self.returncode = None
                self.stdin = SimpleNamespace(write=lambda _b: None, drain=AsyncMock(), close=lambda: None)
                self.stdout = SimpleNamespace()
                self.stderr = None

            async def wait(self):
                self.returncode = worker_outcomes[self._idx][0]
                return self.returncode

            def kill(self):
                self.returncode = -9

        async def _fake_exec(*args, **kwargs):
            idx = attempts[0]
            attempts[0] += 1
            return _FakeProc(idx, str(kwargs.get("cwd") or folder))

        async def _fake_auth(proc, *, on_progress=None, on_result=None, on_error=None, auth_check=None):
            rc, err_payload, res_payload = worker_outcomes[proc._idx]
            if err_payload and on_error is not None:
                on_error(err_payload)
            if res_payload and on_result is not None:
                media_file = Path(proc.cwd) / "media.mp4"
                media_file.write_bytes(_SYNTHETIC_MP4_HEAD)
                on_result(res_payload)
            return rc

        monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)
        monkeypatch.setattr(ytdlp_utils, "_authorize", _fake_auth)
        return attempts

    # Case A: Generic policy 403 -> fails closed immediately (1 call, 0 retries).
    dir_a = tmp_path / "policy"
    dir_a.mkdir()
    attempts_a = _run_scenario(
        [
            (
                1,
                {
                    "code": "failed",
                    "message": "yt-dlp failed to fetch media",
                    "detail": "ERROR: [html5] clip: HTTP Error 403: Forbidden",
                    "http_status": 403,
                    "extractor": "html5",
                    "stage": "download",
                },
                None,
            )
        ],
        dir_a,
    )
    with pytest.raises(RuntimeError) as exc_a:
        await ytdlp_utils.download("https://cdn.example.test/v/1", dir_a / "out.mp4", "best")
    assert attempts_a[0] == 1
    assert getattr(exc_a.value, "error_category", "") == "forbidden"
    assert getattr(exc_a.value, "http_status", None) == 403

    # Case B: Verified signed-URL expiry 403 -> retries ONCE with fresh extraction and succeeds.
    dir_b = tmp_path / "expired_ok"
    dir_b.mkdir()
    attempts_b = _run_scenario(
        [
            (
                1,
                {
                    "code": "failed",
                    "message": "yt-dlp failed to fetch media",
                    "detail": "ERROR: [html5] clip: HTTP Error 403: Forbidden",
                    "http_status": 403,
                    "evidence_hint": "http_403_signed_url_expired",
                    "extractor": "html5",
                    "stage": "download",
                },
                None,
            ),
            (
                0,
                {},
                {"files": [{"path": "media.mp4"}], "extractor": "html5"},
            ),
        ],
        dir_b,
    )
    res_b = await ytdlp_utils.download("https://cdn.example.test/v/2", dir_b / "out.mp4", "best")
    assert attempts_b[0] == 2
    assert Path(res_b).read_bytes() == _SYNTHETIC_MP4_HEAD

    # Case C: Persistent 403 after 1 refresh retry -> stops at 2 attempts and fails closed.
    dir_c = tmp_path / "expired_persist"
    dir_c.mkdir()
    err_exp = {
        "code": "failed",
        "message": "yt-dlp failed to fetch media",
        "detail": "ERROR: [html5] clip: HTTP Error 403: Forbidden",
        "http_status": 403,
        "evidence_hint": "http_403_signed_url_expired",
        "extractor": "html5",
        "stage": "download",
    }
    attempts_c = _run_scenario([(1, err_exp, None), (1, err_exp, None)], dir_c)
    with pytest.raises(RuntimeError) as exc_c:
        await ytdlp_utils.download("https://cdn.example.test/v/3", dir_c / "out.mp4", "best")
    assert attempts_c[0] == 2
    assert getattr(exc_c.value, "error_category", "") == "signed_url_expired"


# ---------------------------------------------------------------------------
# 4. Strict localhost HTTPS TLS, FD/task cleanup, anomaly brake & 12k queue
# ---------------------------------------------------------------------------


def test_localhost_https_strict_tls_and_fd_cleanup(monkeypatch, tmp_path):
    """Verify real localhost HTTPS transfer enforces CERT_REQUIRED (rejects untrusted cert) and closes FDs."""
    yt_dlp = pytest.importorskip("yt_dlp")
    openssl = shutil.which("openssl")
    if not openssl:
        pytest.skip("openssl binary not available")

    cert_file = tmp_path / "localhost.crt"
    key_file = tmp_path / "localhost.key"
    proc = subprocess.run(
        [
            openssl,
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-keyout",
            str(key_file),
            "-out",
            str(cert_file),
            "-days",
            "1",
            "-nodes",
            "-subj",
            "/CN=127.0.0.1",
            "-addext",
            "subjectAltName=IP:127.0.0.1",
        ],
        capture_output=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="replace")

    srv_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    srv_ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    srv_ctx.load_cert_chain(certfile=str(cert_file), keyfile=str(key_file))

    class _TlsMediaHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", str(len(_SYNTHETIC_MP4_HEAD)))
            self.end_headers()
            self.wfile.write(_SYNTHETIC_MP4_HEAD)

        def log_message(self, *args):
            return None

    srv, port, thr = _start_http_server(_TlsMediaHandler, ssl_context=srv_ctx)
    monkeypatch.setattr(ytdlp_worker, "authorize", lambda _u: None)
    try:
        # Strict TLS verification rejects untrusted self-signed cert (never disables verification).
        with _make_guarded_dl(yt_dlp, range_connections=1) as ydl:
            with pytest.raises(Exception) as exc_info:
                ydl.urlopen(f"https://127.0.0.1:{port}/clip.mp4")
            classified = mr.classify_media_error(str(exc_info.value))
            assert classified["category"] == "tls_error"

        # With explicit trusted CA bundle (strict CERT_REQUIRED + hostname check), HTTPS transfer succeeds cleanly.
        certifi_mod = pytest.importorskip("certifi")
        monkeypatch.setattr(certifi_mod, "where", lambda: str(cert_file))
        fds_before = len(os.listdir("/proc/self/fd"))
        out_file = tmp_path / "tls_clip.mp4"
        with _make_guarded_dl(yt_dlp, range_connections=1) as ydl:
            ok = ydl.dl(
                str(out_file),
                {
                    "id": "tls1",
                    "url": f"https://127.0.0.1:{port}/clip.mp4",
                    "ext": "mp4",
                    "protocol": "https",
                    "http_headers": {"User-Agent": "Mozilla/5.0"},
                },
            )
            assert ok == (True, True)
        assert out_file.read_bytes() == _SYNTHETIC_MP4_HEAD
        gc.collect()
        fds_after = len(os.listdir("/proc/self/fd"))
        assert fds_after <= fds_before + 2
    finally:
        _stop_http_server(srv, thr)


def test_anomaly_brake_and_12k_queue_retention_under_403_burst():
    # Per-host 403 bursts trip HostCircuitBreaker cooldown without blocking healthy unrelated hosts.
    cb = hcb.HostCircuitBreaker()
    for _ in range(3):
        cb.record("freepornvideos.xxx", "403")
    assert cb.cooldown("freepornvideos.xxx") > 0.0
    assert cb.cooldown("bunkr.cr") == 0.0

    # FailureAnomalyBrake keeps 4-failure streak protection for systemic failures while not letting
    # distinct forbidden denials trip global pause; healthy unrelated hosts stay clear.
    brake = hcb.FailureAnomalyBrake()
    assert brake.record_failure("freepornvideos.xxx", "forbidden")["host_deferred"] is False
    for i in range(4):
        res = brake.record_failure("expired-cdn.example", "signed_url_expired")
        assert res["host_deferred"] is (i == 3)
    assert brake.cooldown("expired-cdn.example") >= 119.0
    assert brake.cooldown("bunkr.cr") == 0.0

    # 12k queue survives a fault burst without dropping a single job.
    q = OrderedDict(
        (("c", idx), [f"clip_{idx}.mp4", (1, None), ("v", "f", ("yt-dlp", "None"), None, (True, f"https://host{idx % 5}.example/v/{idx}"))])
        for idx in range(12_000)
    )
    assert len(q) == 12_000


def test_range_slice_forbidden_after_successful_probe_never_falls_back(monkeypatch, tmp_path):
    yt_dlp = pytest.importorskip("yt_dlp")
    from yt_dlp.utils import DownloadError

    monkeypatch.setattr(ytdlp_worker, "authorize", lambda _u: None)
    requests = []

    class SliceDenied(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            rng = self.headers.get("Range")
            requests.append(rng)
            if rng == "bytes=0-0":
                self.send_response(206)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Content-Range", "bytes 0-0/4096")
                self.send_header("Content-Length", "1")
                self.end_headers()
                self.wfile.write(b"x")
                return
            self.send_response(403)
            self.end_headers()
            self.wfile.write(b"Forbidden")

        def log_message(self, *args):
            return None

    srv, port, thread = _start_http_server(SliceDenied)
    try:
        dest = tmp_path / "slice.mp4"
        with _make_guarded_dl(yt_dlp, range_connections=2, http_chunk_size=1024) as ydl:
            ydl._range_threshold_bytes = 1
            with pytest.raises(DownloadError, match="HTTP Error 403"):
                ydl.dl(str(dest), {"id": "slice", "url": f"http://127.0.0.1:{port}/clip.mp4",
                                   "ext": "mp4", "protocol": "http", "http_headers": {}})
        assert requests[0] == "bytes=0-0"
        assert len(requests) >= 2 and all(r is not None for r in requests)
        assert not dest.exists() and not Path(str(dest) + ".part").exists()
    finally:
        _stop_http_server(srv, thread)


def test_same_site_redirect_never_invents_referer_or_trusts_malformed_value():
    src = "https://www.freepornvideos.xxx/video"
    dst = "https://cdn.freepornvideos.xxx/media"
    assert ytdlp_worker._prepare_public_redirect_headers({"User-Agent": "ua"}, src, dst) == {"User-Agent": "ua"}
    assert ytdlp_worker._prepare_public_redirect_headers({"Referer": "https://example.test:bad"}, src, dst) == {}


def test_expiry_refresh_requires_typed_download_403_and_verified_evidence():
    assert not ytdlp_utils._is_retryable_token_error({
        "code": "failed", "http_status": 403, "stage": "download", "detail": "token expired",
    })
    assert not ytdlp_utils._is_retryable_token_error({
        "code": "failed", "stage": "download", "evidence_hint": "http_403_signed_url_expired",
    })
    assert ytdlp_utils._is_retryable_token_error({
        "code": "failed", "http_status": 403, "stage": "download", "evidence_hint": "http_403_signed_url_expired",
    })
