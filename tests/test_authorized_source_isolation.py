"""Security regression tests for opt-in exact-origin authorized source transport & UI."""

from __future__ import annotations

import asyncio
import datetime
import http.server
import json
import ssl
import threading
import time
import urllib.request
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from aiohttp.test_utils import TestClient, TestServer
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from yt_dlp import YoutubeDL
from yt_dlp.networking import Request
from yt_dlp.networking._urllib import RedirectHandler, UrllibRH
from yt_dlp.networking.exceptions import CertificateVerifyError, NoSupportingHandlers

from bot.config import _bot
from bot.utils import host_telemetry, quarantine_utils, ytdlp_utils, ytdlp_worker
from bot.utils import source_session_manager as ssm
from bot.utils import source_session_profile as ssp
from bot.web import rbac
from bot.web.server import create_app

SECRET = "synthetic-owner-secret"
AUTH = {"Authorization": "Bearer " + SECRET}
CSRF = {"X-Enc-Dashboard": "1"}
ALLOW_ENV = "YTDLP_AUTHORIZED_SOURCE_METHODS"
ORIGIN = "https://media.example"
NOW = 2_000_000_000
COOKIE_VAL = "SYNTH_COOKIE_SECRET_987654"
STALE_AUTH = "Bearer SYNTH_STALE_AUTH_TOKEN"


def _netscape(
    *,
    domain: str = "media.example",
    path: str = "/",
    name: str = "sess",
    value: str = COOKIE_VAL,
    expires: int = 0,
) -> bytes:
    return (
        "# Netscape HTTP Cookie File\n"
        f"{domain}\tFALSE\t{path}\tTRUE\t{expires}\t{name}\t{value}\n"
    ).encode("ascii")


def _generate_ca_and_leaf(tmp_path: Path, sans: list[str]) -> tuple[Path, Path, Path]:
    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "EncTestCA")])
    now = datetime.datetime.now(datetime.UTC)
    ca_cert = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(hours=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(ca_key, hashes.SHA256())
    )
    leaf_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    leaf_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, sans[0])])
    leaf_cert = (
        x509.CertificateBuilder()
        .subject_name(leaf_name)
        .issuer_name(ca_name)
        .public_key(leaf_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(hours=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.DNSName(h) for h in sans]),
            critical=False,
        )
        .sign(ca_key, hashes.SHA256())
    )
    ca_file = tmp_path / "ca.pem"
    cert_file = tmp_path / "cert.pem"
    key_file = tmp_path / "key.pem"
    ca_file.write_bytes(ca_cert.public_bytes(serialization.Encoding.PEM))
    cert_file.write_bytes(leaf_cert.public_bytes(serialization.Encoding.PEM))
    key_file.write_bytes(
        leaf_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
    )
    return ca_file, cert_file, key_file


class _RecordingTLSServer:
    def __init__(self, cert_file: Path, key_file: Path, routes: dict[str, tuple[int, dict[str, str], bytes]]):
        self.received: list[tuple[str, str, dict[str, str]]] = []
        self._routes = routes
        parent = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format, *args):
                return

            def do_GET(self):
                host = (self.headers.get("Host") or "").lower()
                hdrs = {k.lower(): v for k, v in self.headers.items()}
                parent.received.append((host, self.path, hdrs))
                status, resp_hdrs, body = parent._routes.get(
                    (host, self.path),
                    parent._routes.get(self.path, (404, {}, b"missing")),
                )
                self.send_response(status)
                for k, v in resp_hdrs.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(str(cert_file), str(key_file))
        self.httpd.socket = ctx.wrap_socket(self.httpd.socket, server_side=True)
        self.port = self.httpd.server_address[1]
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *args):
        self.httpd.shutdown()
        self.httpd.server_close()
        self._thread.join(timeout=2)


def _make_guard(origin: str = ORIGIN, *, ttl: int = 600, payload: bytes | None = None):
    now = time.time()
    prof = ssp.parse_exact_origin_profile(
        origin, payload or _netscape(), now=now, expires_at=now + ttl
    )
    return ytdlp_worker._AuthorizedTransportGuard(prof, ssp, now_wall=now)


def _patch_tls_routing(monkeypatch, ca_file: Path, server_port: int, *, verify_ca: bool = True):
    import yt_dlp.networking._helper as ydl_helper
    import yt_dlp.networking._urllib as ydl_urllib

    orig_create = ydl_helper.create_connection

    def fake_create_connection(address, *args, **kwargs):
        return orig_create(("127.0.0.1", server_port), *args, **kwargs)

    monkeypatch.setattr(ydl_helper, "create_connection", fake_create_connection)
    monkeypatch.setattr(ydl_urllib, "create_connection", fake_create_connection, raising=False)
    monkeypatch.setattr(ytdlp_worker, "authorize", lambda _url: None)

    orig_make = UrllibRH._make_sslcontext

    def test_make_sslcontext(self, legacy_ssl_support=None):
        ctx = orig_make(self, legacy_ssl_support=False)
        if verify_ca:
            ctx.load_verify_locations(cafile=str(ca_file))
        return ctx

    monkeypatch.setattr(UrllibRH, "_make_sslcontext", test_make_sslcontext)


def test_allowlist_disabled_by_default_and_rejects_wildcards(monkeypatch):
    monkeypatch.delenv(ALLOW_ENV, raising=False)
    assert ssm.configured_allowlist() == frozenset()
    assert not ssm.is_authorized_mode_enabled()
    assert not ssm.is_method_allowlisted(ORIGIN)

    monkeypatch.setenv(
        ALLOW_ENV,
        "exact_origin_cookie@https://*,exact_origin_cookie@http://media.example,"
        "exact_origin_cookie@https://media.example:8443,"
        "exact_origin_cookie@https://media.example/path,"
        "unknown_method@https://media.example,"
        "exact_origin_cookie@https://media.example",
    )
    assert ssm.configured_allowlist() == frozenset({(ssm.SUPPORTED_METHOD, ORIGIN)})
    assert not ssm.is_method_allowlisted("https://sub.media.example")
    assert not ssm.is_method_allowlisted("https://cdn.example")
    assert not ssm.is_method_allowlisted("http://media.example")
    assert not ssm.is_method_allowlisted("https://media.example:8443")


def test_tls_final_dispatch_exact_origin_redirects_downgrade_cookies_and_range(monkeypatch, tmp_path):
    ca_file, cert_file, key_file = _generate_ca_and_leaf(
        tmp_path, ["media.example", "cdn.example", "sub.media.example"]
    )
    routes = {
        "/watch": (
            200,
            {"Set-Cookie": "evil_adopt=YES; Path=/; Secure"},
            b"ok-watch",
        ),
        "/after-set-cookie": (200, {}, b"ok-after"),
        "/to-cdn": (302, {"Location": "https://cdn.example/asset"}, b""),
        "/to-sub": (302, {"Location": "https://sub.media.example/chunk"}, b""),
        "/to-port": (302, {"Location": "https://media.example:8443/alt"}, b""),
        "/to-http": (302, {"Location": "http://media.example/plain"}, b""),
        "/asset": (200, {}, b"ok-cdn"),
        "/chunk": (200, {}, b"ok-sub"),
        "/alt": (200, {}, b"ok-alt"),
    }
    guard = _make_guard()
    monkeypatch.setattr(ytdlp_worker, "_active_auth_guard", guard)

    with _RecordingTLSServer(cert_file, key_file, routes) as srv:
        _patch_tls_routing(monkeypatch, ca_file, srv.port, verify_ca=True)
        cls = ytdlp_worker._make_guarded_cls(
            RedirectHandler,
            UrllibRH,
            YoutubeDL,
            height_cap=720,
            mode="download",
            source_cover=True,
            auth_guard=guard,
        )
        with cls(
            {
                "quiet": True,
                "cookiefile": str(tmp_path / "global.txt"),
                "http_headers": {
                    "Authorization": STALE_AUTH,
                    "Cookie": "global=LEAK",
                    "X-Custom-Token": "SECRET_CUSTOM",
                    "Referer": "https://media.example/?token=SECRET_REF",
                },
                "nocheckcertificate": True,
                "legacyserverconnect": True,
            }
        ) as ydl:
            assert isinstance(ydl.cookiejar, ytdlp_worker._InertCookieJar)
            assert ydl.params["http_headers"] == {}
            assert ydl.params["nocheckcertificate"] is False

            # 1. Exact origin gets exact cookie + Accept-Encoding: identity, NO inherited auth/custom headers
            resp = ydl.urlopen(
                Request(
                    ORIGIN + "/watch",
                    headers={
                        "Authorization": STALE_AUTH,
                        "Cookie": "injected=EVIL",
                        "X-Api-Key": "KEY_LEAK",
                        "Range": "bytes=0-1023",
                    },
                )
            )
            assert resp.read() == b"ok-watch"
            host, path, hdrs = srv.received[-1]
            assert host == "media.example"
            assert path == "/watch"
            assert hdrs.get("cookie") == f"sess={COOKIE_VAL}"
            assert hdrs.get("accept-encoding") == "identity"
            assert hdrs.get("range") == "bytes=0-1023"
            assert "authorization" not in hdrs
            assert "x-api-key" not in hdrs
            assert "x-custom-token" not in hdrs
            assert "referer" not in hdrs

            # 2. Server Set-Cookie MUST NOT be adopted
            assert ydl.urlopen(Request(ORIGIN + "/after-set-cookie")).read() == b"ok-after"
            assert srv.received[-1][2].get("cookie") == f"sess={COOKIE_VAL}"
            assert "evil_adopt" not in (srv.received[-1][2].get("cookie") or "")

            # 3. Cross-origin, subdomain, and non-default port redirects strip ALL cookies & auth
            for redir_path, expected_host, expected_body in (
                ("/to-cdn", "cdn.example", b"ok-cdn"),
                ("/to-sub", "sub.media.example", b"ok-sub"),
                ("/to-port", "media.example:8443", b"ok-alt"),
            ):
                res = ydl.urlopen(
                    Request(
                        ORIGIN + redir_path,
                        headers={
                            "Authorization": STALE_AUTH,
                            "X-Session-Id": "SESSION_LEAK",
                            "Referer": "https://media.example/private?sig=123",
                        },
                    )
                )
                assert res.read() == expected_body
                rhost, _, rhdrs = srv.received[-1]
                assert rhost == expected_host
                assert "cookie" not in rhdrs
                assert "authorization" not in rhdrs
                assert "x-session-id" not in rhdrs
                assert "referer" not in rhdrs
                assert "origin" not in rhdrs

            # 4. HTTP downgrade redirect is strictly blocked (no plaintext request hits server)
            before = len(srv.received)
            with pytest.raises(Exception) as exc_info:
                ydl.urlopen(Request(ORIGIN + "/to-http"))
            assert "unauthorized_source" in str(exc_info.value) or isinstance(
                exc_info.value, PermissionError
            )
            assert len(srv.received) == before + 1  # only the initial HTTPS request

            # 5. Proxies are rejected
            with pytest.raises((NoSupportingHandlers, PermissionError)):
                ydl.urlopen(Request(ORIGIN + "/watch", proxies={"https": "http://127.0.0.1:8080"}))

            # 6. Direct HTTP (non-HTTPS) is rejected
            with pytest.raises(PermissionError):
                ydl.urlopen(Request("http://media.example/watch"))

            # 7. Fallback HTTP handler do_open strips inherited headers & re-projects exact origin
            ka_cls = ytdlp_worker._make_keepalive_http_handler(
                yt_dlp_http_handler(),
                __import__("yt_dlp.networking._helper", fromlist=["create_connection"]).create_connection,
                ytdlp_worker._KeepAlivePool(),
                auth_guard=guard,
            )
            ctx = ssl.create_default_context(cafile=str(ca_file))
            ka = ka_cls(context=ctx)
            req = urllib.request.Request(
                ORIGIN + "/after-set-cookie",
                headers={"Authorization": STALE_AUTH, "Cookie": "bad=1", "Range": "bytes=0-1\r\nX-Evil: 1"},
            )
            raw_resp = ka.do_open(
                lambda h, timeout=None: __import__("http.client").client.HTTPSConnection(
                    h, timeout=timeout, context=ctx
                ),
                req,
            )
            assert raw_resp.read() == b"ok-after"
            fb_hdrs = srv.received[-1][2]
            assert fb_hdrs.get("cookie") == f"sess={COOKIE_VAL}"
            assert "authorization" not in fb_hdrs
            assert "range" not in fb_hdrs
            assert "x-evil" not in fb_hdrs

            # 8. Revocation immediately fails closed on subsequent dispatch
            guard.mark_revoked()
            with pytest.raises(PermissionError, match="session_revoked"):
                ydl.urlopen(Request(ORIGIN + "/watch"))


def yt_dlp_http_handler():
    from yt_dlp.networking._urllib import HTTPHandler

    return HTTPHandler


def test_invalid_tls_cert_rejected_in_authorized_mode(monkeypatch, tmp_path):
    ca_file, cert_file, key_file = _generate_ca_and_leaf(tmp_path, ["wrong.example"])
    guard = _make_guard()
    monkeypatch.setattr(ytdlp_worker, "_active_auth_guard", guard)

    with _RecordingTLSServer(cert_file, key_file, {"/watch": (200, {}, b"nope")}) as srv:
        # verify_ca=False simulates an untrusted self-signed cert / wrong hostname
        _patch_tls_routing(monkeypatch, ca_file, srv.port, verify_ca=False)
        cls = ytdlp_worker._make_guarded_cls(
            RedirectHandler, UrllibRH, YoutubeDL, height_cap=720, mode="download", auth_guard=guard
        )
        with cls({"quiet": True, "nocheckcertificate": True}) as ydl, pytest.raises(CertificateVerifyError):
            ydl.urlopen(Request(ORIGIN + "/watch"))
    assert srv.received == []


def test_expiry_and_clock_rewind_fail_closed():
    now = time.time()
    prof = ssp.parse_exact_origin_profile(
        ORIGIN, _netscape(), now=now, expires_at=now + 30
    )
    guard = ytdlp_worker._AuthorizedTransportGuard(
        prof, ssp, now_wall=now, now_mono=100.0
    )
    assert guard.is_live(now_wall=now + 10, now_mono=110.0)
    # Expired by wall clock
    assert not guard.is_live(now_wall=now + 30, now_mono=110.0)
    # Expired by monotonic clock even if wall clock is still valid
    assert not guard.is_live(now_wall=now + 10, now_mono=130.0)
    # Clock rewind rejected
    assert not guard.is_live(now_wall=now - 1, now_mono=105.0)
    assert not guard.is_live(now_wall=now + 5, now_mono=99.0)


def test_ranged_http_ignores_info_headers_and_aborts_on_revoke(monkeypatch):
    guard = _make_guard()
    seen = []

    class FakeYdl:
        _auth_guard = guard
        _progress_hooks = ()

        def urlopen(self, req):
            seen.append(dict(req.headers))
            guard.mark_revoked()
            raise PermissionError("session_revoked")

        def _calc_headers(self, info):
            raise AssertionError("_calc_headers must not be called in authorized mode")

    with pytest.raises(PermissionError, match="session_revoked"):
        ytdlp_worker._download_ranged_http(
            FakeYdl(),
            "out.mp4",
            {
                "url": ORIGIN + "/video.mp4",
                "http_headers": {
                    "Authorization": STALE_AUTH,
                    "Cookie": "stale=1",
                    "X-Secret": "LEAK",
                },
            },
            range_connections=2,
            threshold_bytes=1,
            buffer_size=1024,
            reserve=0,
        )
    assert seen == [{"Range": "bytes=0-0"}]


def test_spawn_worker_stdin_only_and_no_global_cookie_or_header_inheritance(monkeypatch):
    monkeypatch.setenv("YTDLP_COOKIES_FILE", "/nonexistent/secret-cookie.txt")
    monkeypatch.setenv("YTDLP_EXTRA_HEADERS", json.dumps({"Authorization": STALE_AUTH}))
    assert ytdlp_utils._resolve_cookies_and_headers(authorized_mode=True) == (None, {})

    captured = {}

    class FakeStdin:
        def write(self, data):
            captured["stdin"] = data.decode()

        async def drain(self):
            return

        def close(self):
            return

    class FakeProc:
        stdin = FakeStdin()
        stdout = None
        stderr = None
        returncode = 0
        pid = 12345

    async def fake_spawn(fn, *argv, **kw):
        captured["argv"] = argv
        captured["env"] = kw.get("env")
        return FakeProc()

    monkeypatch.setattr(ytdlp_utils, "spawn_child", fake_spawn)
    ephemeral = {"origin": ORIGIN, "created_at": NOW, "expires_at": NOW + 60, "records": [["/", "s", COOKIE_VAL, NOW + 60]]}
    asyncio.run(
        ytdlp_utils._spawn_worker(
            "/tmp",
            {"mode": "download", "url": ORIGIN + "/v", "cookies_file": "/bad", "headers": {"Authorization": STALE_AUTH}},
            authorized_payload=ephemeral,
        )
    )
    assert COOKIE_VAL not in " ".join(captured["argv"])
    assert STALE_AUTH not in " ".join(captured["argv"])
    assert COOKIE_VAL not in json.dumps(captured["env"])
    sent = json.loads(captured["stdin"])
    assert "cookies_file" not in sent
    assert "headers" not in sent
    assert sent["source_cover"] is False
    assert sent["authorized_source_profile"]["origin"] == ORIGIN


def test_worker_suppresses_malicious_metadata_and_fallbacks(monkeypatch, tmp_path):
    guard = _make_guard()
    cls = ytdlp_worker._make_guarded_cls(
        RedirectHandler, UrllibRH, YoutubeDL, height_cap=720, mode="download", source_cover=True, auth_guard=guard
    )
    with cls({"quiet": True}) as ydl:
        monkeypatch.setattr(ytdlp_worker, "authorize", lambda _u: None)
        with patch.object(YoutubeDL, "process_info", lambda self, info: info):
            ydl.process_info(
                {
                    "id": "SECRET_ID",
                    "title": f"leak {COOKIE_VAL}",
                    "uploader": "private_user",
                    "extractor": "CustomIE",
                    "duration": 12.0,
                    "height": 720,
                    "url": ORIGIN + "/video.mp4",
                    "thumbnail": "https://cdn.example/priv?sig=SECRET_SIG",
                    "thumbnails": [{"url": "https://cdn.example/t.jpg?tok=SECRET_TOK", "width": 100, "height": 100}],
                }
            )
        assert ydl.recorded_meta == {"duration": 12.0, "height": 720}
        assert COOKIE_VAL not in json.dumps(ydl.recorded_meta)
        assert "SECRET_SIG" not in json.dumps(ydl.recorded_meta)

    # _log_worker_failure emits only enum code in authorized mode (no raw detail/cookie in logs)
    logs = []
    monkeypatch.setattr(ytdlp_utils.LOGS, "error", lambda fmt, *args: logs.append(fmt % args))
    classified = ytdlp_utils._log_worker_failure(
        "download",
        1,
        {"code": "session_expired", "message": COOKIE_VAL, "detail": STALE_AUTH},
        authorized_mode=True,
    )
    assert classified == {"category": "session_expired", "summary": "session_expired"}
    assert COOKIE_VAL not in " ".join(logs)
    assert STALE_AUTH not in " ".join(logs)


def test_revocation_kills_proc_and_checkout_fails_closed(monkeypatch):
    ssm.source_sessions.clear_all_for_test()
    monkeypatch.setenv(ALLOW_ENV, f"{ssm.SUPPORTED_METHOD}@{ORIGIN}")
    created = ssm.source_sessions.create_session(
        origin=ORIGIN, cookie_export=_netscape(), ttl_seconds=300, job_id="job123"
    )
    killed = []
    fake_proc = MagicMock()
    lease = ssm.source_sessions.bind_queue_job(
        created["session_id"], (1, 10), expected_job_id="job123", expected_origin=ORIGIN
    )
    assert lease.bind_proc(fake_proc, killed.append)
    assert ssm.source_sessions.revoke(created["session_id"], terminate_fn=killed.append) == 1
    assert killed == [fake_proc]
    with pytest.raises(ssm.SourceSessionError) as exc:
        ssm.source_sessions.checkout_for_queue_job((1, 10), ORIGIN + "/watch")
    assert exc.value.code == "session_revoked"
    ssm.source_sessions.clear_all_for_test()


def test_owner_rbac_csrf_and_selective_replay_endpoints(monkeypatch):
    ssm.source_sessions.clear_all_for_test()
    monkeypatch.delenv(ALLOW_ENV, raising=False)
    monkeypatch.setattr(_bot, "queue", {}, raising=False)
    monkeypatch.setattr(_bot, "queue_meta", {}, raising=False)
    monkeypatch.setattr(_bot, "quarantine", {}, raising=False)

    fake_url = ORIGIN + "/watch?id=1"
    held_token = "tokabc123"
    fake_rec = {
        "name": "clip.mkv",
        "reason": "Authentication required (HTTP 401) — valid credentials or a public link",
        "err_type": "DOWNLOAD",
        "queue_id": [100, 200],
        "queue_id_is_tuple": True,
        "queue_meta": {"priority": 1, "yt_url": fake_url},
        "job_entry": ["clip.mkv", "clip.mkv", [0, 0, ["yt-dlp", 720], 0, [True, fake_url]]],
    }
    monkeypatch.setattr(_bot, "quarantine", {held_token: {"record": fake_rec, "count": 1, "held": True}}, raising=False)

    async def _run():
        app = create_app(SECRET)
        async with TestClient(TestServer(app)) as c:
            base_url = str(c.make_url("/"))[:-1]
            csrf_headers = {**AUTH, **CSRF, "Origin": base_url}

            # Default disabled
            assert (await c.get("/api/settings/source-sessions")).status == 401
            st_res = await c.get("/api/settings/source-sessions", headers=AUTH)
            assert st_res.status == 200
            assert st_res.headers["Cache-Control"] == "no-store"
            st = await st_res.json()
            assert st["enabled"] is False
            assert st["status"] == "unauthorized_source"
            assert st["status_label"] == "unauthorized source"

            # Create rejected while disabled
            res = await c.post(
                "/api/settings/source-sessions/create",
                headers=csrf_headers,
                json={"origin": ORIGIN, "job_id": held_token, "cookie_export": _netscape().decode()},
            )
            assert res.status == 403
            assert (await res.json()) == {"ok": False, "error": "unauthorized_source"}

            # Enable allowlist for exact origin
            monkeypatch.setenv(ALLOW_ENV, f"{ssm.SUPPORTED_METHOD}@{ORIGIN}")

            # Non-owner RBAC rejected
            for role in ("admin", "operator", "viewer", "ingest"):
                monkeypatch.setattr(rbac, "is_enabled", lambda: True)
                monkeypatch.setattr(rbac, "is_snapshot_ready", lambda: True)
                monkeypatch.setattr(rbac, "verify_key", lambda _k, r=role: {"id": "k", "role": r})
                assert rbac.required_permission("GET", "/api/settings/source-sessions") == "owner"
                assert rbac.required_permission("POST", "/api/settings/source-sessions/create") == "owner"
                assert (await c.get("/api/settings/source-sessions", headers={"Authorization": "Bearer scoped"})).status == 403

            # CSRF rejected without X-Enc-Dashboard
            res_csrf = await c.post(
                "/api/settings/source-sessions/create",
                headers={**AUTH, "Origin": base_url},
                json={"origin": ORIGIN, "job_id": held_token, "cookie_export": _netscape().decode()},
            )
            assert res_csrf.status == 403

            # Password field rejected
            res_pw = await c.post(
                "/api/settings/source-sessions/create",
                headers=csrf_headers,
                json={
                    "origin": ORIGIN,
                    "job_id": held_token,
                    "cookie_export": _netscape().decode(),
                    "password": "NEVER",
                },
            )
            assert res_pw.status == 400
            assert (await res_pw.json()) == {"ok": False, "error": "invalid_request"}

            # Valid create returns no secrets
            ok_res = await c.post(
                "/api/settings/source-sessions/create",
                headers=csrf_headers,
                json={
                    "origin": ORIGIN,
                    "job_id": held_token,
                    "ttl_seconds": 300,
                    "cookie_export": _netscape().decode(),
                },
            )
            assert ok_res.status == 200
            body_text = await ok_res.text()
            assert COOKIE_VAL not in body_text
            sess = json.loads(body_text)["session"]
            assert sess["status"] == "authorized_supported_session"
            assert sess["status_label"] == "authorized supported session"

            # Selective replay requeues ONLY the chosen job and never writes secrets to queue_meta
            monkeypatch.setattr("bot.utils.db_utils.save2db", lambda *a, **kw: asyncio.sleep(0, result=True))
            monkeypatch.setattr(quarantine_utils, "commit", lambda data: setattr(_bot, "quarantine", data) or True)
            monkeypatch.setattr("bot.utils.backup_utils.change_config_locked", _fake_change_config)
            monkeypatch.setattr("bot.workers.handlers.queue.sync_active_queue_uids", lambda: None)
            monkeypatch.setattr("bot.utils.batch_utils.retry_needs_batch_selection", lambda q, e: False)
            monkeypatch.setattr("bot.utils.web_subs.retry_metadata", lambda m: dict(m))

            rev = quarantine_utils.revision(quarantine_utils.held_rows())
            rep = await c.post(
                "/api/settings/source-sessions/replay",
                headers=csrf_headers,
                json={"id": held_token, "session_id": sess["session_id"], "revision": rev},
            )
            assert rep.status == 200
            rep_json = await rep.json()
            assert rep_json == {"ok": True, "status": "authorized_supported_session", "requeued": 1}
            assert (100, 200) in _bot.queue
            meta_dump = json.dumps(list(_bot.queue_meta.values()))
            assert COOKIE_VAL not in meta_dump
            assert sess["session_id"] not in meta_dump

            # Revoke clears session & fails closed on checkout
            rev_res = await c.post(
                "/api/settings/source-sessions/revoke",
                headers=csrf_headers,
                json={"session_id": sess["session_id"]},
            )
            assert rev_res.status == 200
            assert (await rev_res.json()) == {"ok": True, "revoked": 1}
            with pytest.raises(ssm.SourceSessionError) as exc:
                ssm.source_sessions.checkout_for_queue_job((100, 200), fake_url)
            assert exc.value.code == "session_revoked"

            # Status reports expired after revocation
            st_after = await (await c.get("/api/settings/source-sessions", headers=AUTH)).json()
            assert st_after["status"] == "expired"
            assert st_after["status_label"] == "expired"
            assert COOKIE_VAL not in json.dumps(st_after)

            # Bounded session count enforced
            for idx in range(ssm.MAX_SESSIONS):
                ssm.source_sessions.create_session(
                    origin=ORIGIN, cookie_export=_netscape(), ttl_seconds=300, job_id=f"j{idx}"
                )
            with pytest.raises(ssm.SourceSessionError) as lim_exc:
                ssm.source_sessions.create_session(
                    origin=ORIGIN, cookie_export=_netscape(), ttl_seconds=300, job_id="overflow"
                )
            assert lim_exc.value.code == "session_limit_reached"

    async def _fake_change_config(_key, fn, data):
        fn(data)

    host_telemetry.clear_host_telemetry()
    asyncio.run(_run())
    assert COOKIE_VAL not in json.dumps(host_telemetry.get_host_health_snapshot())
    ssm.source_sessions.clear_all_for_test()
