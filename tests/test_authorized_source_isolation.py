"""Security regression tests for opt-in exact-origin authorized source transport & UI."""

from __future__ import annotations

import asyncio
import http.server
import json
import shutil
import ssl
import subprocess
import threading
import time
import urllib.request
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from aiohttp.test_utils import TestClient, TestServer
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
    openssl = shutil.which("openssl")
    assert openssl is not None, "openssl CLI required for synthetic TLS tests"
    ca_key = tmp_path / "ca.key"
    ca_file = tmp_path / "ca.pem"
    key_file = tmp_path / "key.pem"
    csr_file = tmp_path / "leaf.csr"
    cert_file = tmp_path / "cert.pem"
    ext_file = tmp_path / "ext.cnf"
    san_csv = ",".join(f"DNS:{host}" for host in sans)
    ext_file.write_text(
        f"subjectAltName={san_csv}\nbasicConstraints=CA:FALSE\nkeyUsage=digitalSignature,keyEncipherment\n",
        encoding="ascii",
    )
    subprocess.run(
        [
            openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes",
            "-keyout", str(ca_key), "-out", str(ca_file),
            "-days", "1", "-subj", "/CN=EncTestCA",
            "-addext", "basicConstraints=critical,CA:TRUE",
            "-addext", "keyUsage=critical,keyCertSign,cRLSign",
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    subprocess.run(
        [
            openssl, "req", "-newkey", "rsa:2048", "-nodes",
            "-keyout", str(key_file), "-out", str(csr_file),
            "-subj", f"/CN={sans[0]}",
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    subprocess.run(
        [
            openssl, "x509", "-req", "-in", str(csr_file),
            "-CA", str(ca_file), "-CAkey", str(ca_key), "-CAcreateserial",
            "-out", str(cert_file), "-days", "1", "-extfile", str(ext_file),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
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
            assert rep_json == {
                "ok": True,
                "status": "authorized_supported_session",
                "store": "quarantine",
                "requeued": 1,
            }
            assert (100, 200) in _bot.queue
            qmeta = _bot.queue_meta[(100, 200)]
            assert qmeta[ssm.AUTH_REQUIRED_META_KEY] is True
            assert qmeta[ssm.AUTH_REQUIRED_ORIGIN_KEY] == ORIGIN
            assert qmeta[ssm.AUTH_REQUIRED_METHOD_KEY] == ssm.SUPPORTED_METHOD
            assert qmeta[ssm.AUTH_REQUIRED_JOB_KEY] == held_token
            meta_dump = json.dumps(list(_bot.queue_meta.values()))
            assert COOKIE_VAL not in meta_dump
            assert sess["session_id"] not in meta_dump

            # Revoke clears session & fails closed on repeated checkouts (sticky)
            rev_res = await c.post(
                "/api/settings/source-sessions/revoke",
                headers=csrf_headers,
                json={"session_id": sess["session_id"]},
            )
            assert rev_res.status == 200
            assert (await rev_res.json()) == {"ok": True, "revoked": 1}
            for _ in range(2):
                with pytest.raises(ssm.SourceSessionError) as exc:
                    ssm.source_sessions.checkout_for_queue_job(
                        (100, 200),
                        fake_url,
                        auth_required=True,
                        expected_origin=ORIGIN,
                        expected_method=ssm.SUPPORTED_METHOD,
                        expected_job_id=held_token,
                    )
                assert exc.value.code == "session_revoked"

            # Status reports revoked after explicit revocation
            st_after = await (await c.get("/api/settings/source-sessions", headers=AUTH)).json()
            assert st_after["status"] == "revoked"
            assert st_after["status_label"] == "revoked"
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


def test_failed_jobs_replay_marker_rollback_and_1223_consistency(monkeypatch):
    ssm.source_sessions.clear_all_for_test()
    monkeypatch.setenv(ALLOW_ENV, f"{ssm.SUPPORTED_METHOD}@{ORIGIN}")
    monkeypatch.setattr(_bot, "queue", {}, raising=False)
    monkeypatch.setattr(_bot, "queue_meta", {}, raising=False)
    monkeypatch.setattr(_bot, "quarantine", {}, raising=False)

    url_a = ORIGIN + "/video/a"
    url_b = ORIGIN + "/video/b"
    rec_a = {
        "queue_id": (301, 1),
        "name": "failed-a.mkv",
        "reason": "Authentication required (HTTP 401) — valid credentials or a public link",
        "err_type": "DOWNLOAD",
        "category": "AUTH_OR_POLICY",
        "is_transient": False,
        "timestamp": 1700000001.0,
        "queue_meta": {"priority": 1, "file_unique_id": "uid-a", "cookie": "stale-drop"},
        "job_entry": ["failed-a.mkv", "failed-a.mkv", [0, 0, ["yt-dlp", 720], 0, [True, url_a]]],
    }
    rec_b = {
        "queue_id": (302, 1),
        "name": "failed-b.mkv",
        "reason": "Access forbidden (HTTP 403) — blocked by host",
        "err_type": "DOWNLOAD",
        "category": "AUTH_OR_POLICY",
        "is_transient": False,
        "timestamp": 1700000002.0,
        "queue_meta": {"priority": 1, "file_unique_id": "uid-b"},
        "job_entry": ["failed-b.mkv", "failed-b.mkv", [0, 0, ["yt-dlp", 720], 0, [True, url_b]]],
    }
    monkeypatch.setattr(_bot, "failed_jobs", [rec_a, rec_b], raising=False)

    from bot.workers.auto import transcode_retry

    # #1223 persistence boundary consistency with non-secret source_auth_required marker
    marked = {
        "queue_id": (399, 1),
        "name": "marked.mkv",
        "reason": "session_expired",
        "err_type": "DOWNLOAD",
        "category": "NETWORK",
        "is_transient": True,
        "timestamp": 1700000003.0,
        "queue_meta": ssm.build_auth_required_marker(
            origin=ORIGIN, method=ssm.SUPPORTED_METHOD, job_id="fj-deadbeef"
        ),
        "job_entry": ["marked.mkv", "marked.mkv", [0, 0, ["yt-dlp", 720], 0, [True, url_a]]],
    }
    assert transcode_retry.is_source_access_blocked(marked) is True
    assert transcode_retry.is_login_eligible_for_auth_session(marked) is True
    assert transcode_retry.is_login_eligible_for_auth_session(dict(marked, queue_meta={})) is False
    ser = transcode_retry._serialize_failed_job_record(marked)
    deser = transcode_retry._deserialize_failed_job_record(ser)
    for row in (ser, deser):
        assert row["category"] == "AUTH_OR_POLICY"
        assert row["is_transient"] is False
        assert row["recovery_category"] == "auth_or_policy"
        assert row["queue_meta"][ssm.AUTH_REQUIRED_META_KEY] is True

    saved_states = []

    async def _save_ok(*_a, **_kw):
        saved_states.append(
            (dict(_bot.queue), {k: dict(v) for k, v in _bot.queue_meta.items()})
        )
        return True

    async def _run():
        app = create_app(SECRET)
        async with TestClient(TestServer(app)) as c:
            base_url = str(c.make_url("/"))[:-1]
            csrf_headers = {**AUTH, **CSRF, "Origin": base_url}

            st = await (await c.get("/api/settings/source-sessions", headers=AUTH)).json()
            assert st["failed_jobs_revision"]
            fj_jobs = [j for j in st["blocked_jobs"] if j["store"] == "failed_jobs"]
            assert len(fj_jobs) == 2
            job_a = next(j for j in fj_jobs if j["name"] == "failed-a.mkv")
            assert job_a["id"].startswith("fj-")
            job_b = next(j for j in fj_jobs if j["name"] == "failed-b.mkv")
            assert job_b["login_eligible"] is False and not job_b["allowlisted"]
            assert "policy_restricted" in job_b["eligibility"]["blockers"]
            denied_auth = await c.post(
                "/api/settings/source-sessions/create", headers=csrf_headers,
                json={"origin": ORIGIN, "job_id": job_b["id"], "store": "failed_jobs",
                      "ttl_seconds": 300, "cookie_export": _netscape().decode()},
            )
            assert denied_auth.status == 403
            assert len(_bot.failed_jobs) == 2 and not _bot.queue

            # Ordinary Failed Jobs bulk/auto retry still refuses auth-blocked rows
            from bot.workers.handlers import media_tools

            req_n, _, unret_n = await media_tools._requeue_failed_jobs(only_transient=False)
            assert (req_n, unret_n) == (0, 2)

            # Create session for ordinary Failed Job A only
            c_res = await c.post(
                "/api/settings/source-sessions/create",
                headers=csrf_headers,
                json={
                    "origin": ORIGIN,
                    "job_id": job_a["id"],
                    "store": "failed_jobs",
                    "ttl_seconds": 300,
                    "cookie_export": _netscape().decode(),
                },
            )
            assert c_res.status == 200
            sess = (await c_res.json())["session"]
            assert sess["store"] == "failed_jobs"

            monkeypatch.setattr("bot.utils.db_utils.save2db", _save_ok)
            monkeypatch.setattr("bot.workers.handlers.queue.sync_active_queue_uids", lambda: None)
            monkeypatch.setattr("bot.utils.batch_utils.retry_needs_batch_selection", lambda q, e: False)
            monkeypatch.setattr("bot.utils.web_subs.retry_metadata", lambda m: dict(m))

            # Stale revision fails closed without touching queue or failed_jobs
            stale = await c.post(
                "/api/settings/source-sessions/replay",
                headers=csrf_headers,
                json={
                    "id": job_a["id"],
                    "store": "failed_jobs",
                    "session_id": sess["session_id"],
                    "revision": "0000000000000000",
                },
            )
            assert stale.status == 409
            assert not _bot.queue and len(_bot.failed_jobs) == 2

            # Failure during failed_jobs commit rolls back queue, failed_jobs, and keeps lease usable
            async def _fail_change(_key, _fn, *_args):
                raise RuntimeError("disk full")

            monkeypatch.setattr("bot.utils.backup_utils.change_config_locked", _fail_change)
            fail_res = await c.post(
                "/api/settings/source-sessions/replay",
                headers=csrf_headers,
                json={
                    "id": job_a["id"],
                    "store": "failed_jobs",
                    "session_id": sess["session_id"],
                    "revision": job_a["revision"],
                },
            )
            assert fail_res.status == 503
            assert not _bot.queue
            assert len(_bot.failed_jobs) == 2
            assert ssm.source_sessions.get_lease(sess["session_id"]).is_live()

            # Crash between queue commit and in-memory binding: non-secret marker is ALREADY persisted
            def _boom_bind(*_a, **_kw):
                raise ssm.SourceSessionError("session_expired", http_status=403)

            monkeypatch.setattr(ssm.source_sessions, "bind_queue_job", _boom_bind)
            crash_res = await c.post(
                "/api/settings/source-sessions/replay",
                headers=csrf_headers,
                json={
                    "id": job_a["id"],
                    "store": "failed_jobs",
                    "session_id": sess["session_id"],
                    "revision": job_a["revision"],
                },
            )
            assert crash_res.status == 403
            committed_meta = saved_states[-2][1][(301, 1)]
            assert committed_meta[ssm.AUTH_REQUIRED_META_KEY] is True
            assert committed_meta[ssm.AUTH_REQUIRED_ORIGIN_KEY] == ORIGIN
            assert committed_meta[ssm.AUTH_REQUIRED_METHOD_KEY] == ssm.SUPPORTED_METHOD
            assert committed_meta[ssm.AUTH_REQUIRED_JOB_KEY] == job_a["id"]
            assert "cookie" not in committed_meta
            assert COOKIE_VAL not in json.dumps(committed_meta)
            assert sess["session_id"] not in json.dumps(committed_meta)
            # And rollback restored queue & kept both failed jobs intact
            assert not _bot.queue and len(_bot.failed_jobs) == 2

            # Now succeed cleanly on selective replay of ONLY failed-a.mkv
            monkeypatch.undo()
            monkeypatch.setenv(ALLOW_ENV, f"{ssm.SUPPORTED_METHOD}@{ORIGIN}")
            monkeypatch.setattr(_bot, "queue", {}, raising=False)
            monkeypatch.setattr(_bot, "queue_meta", {}, raising=False)
            monkeypatch.setattr(_bot, "quarantine", {}, raising=False)
            monkeypatch.setattr(_bot, "failed_jobs", [rec_a, rec_b], raising=False)
            monkeypatch.setattr("bot.utils.db_utils.save2db", _save_ok)
            monkeypatch.setattr("bot.workers.handlers.queue.sync_active_queue_uids", lambda: None)
            monkeypatch.setattr("bot.utils.batch_utils.retry_needs_batch_selection", lambda q, e: False)
            monkeypatch.setattr("bot.utils.web_subs.retry_metadata", lambda m: dict(m))

            async def _commit_ok(_key, fn, *args):
                assert fn(*args) is not False

            monkeypatch.setattr("bot.utils.backup_utils.change_config_locked", _commit_ok)
            monkeypatch.setattr("bot.workers.auto.transcode.persist_failed_jobs", lambda: True)

            ok_rep = await c.post(
                "/api/settings/source-sessions/replay",
                headers=csrf_headers,
                json={
                    "id": job_a["id"],
                    "store": "failed_jobs",
                    "session_id": sess["session_id"],
                    "revision": job_a["revision"],
                },
            )
            assert ok_rep.status == 200
            assert (await ok_rep.json()) == {
                "ok": True,
                "status": "authorized_supported_session",
                "store": "failed_jobs",
                "requeued": 1,
            }
            assert list(_bot.queue.keys()) == [(301, 1)]
            assert [r["name"] for r in _bot.failed_jobs] == ["failed-b.mkv"]
            assert _bot.queue_meta[(301, 1)][ssm.AUTH_REQUIRED_META_KEY] is True
            assert "cookie" not in _bot.queue_meta[(301, 1)]
            # Original snapshot must not have been mutated in place
            assert rec_a["queue_meta"].get("cookie") == "stale-drop"

    asyncio.run(_run())
    ssm.source_sessions.clear_all_for_test()


def test_restart_expired_revoked_and_height_independent_enforcement(monkeypatch, tmp_path):
    from bot.workers.downloaders.download import Downloader

    ssm.source_sessions.clear_all_for_test()
    monkeypatch.setenv(ALLOW_ENV, f"{ssm.SUPPORTED_METHOD}@{ORIGIN}")
    url = ORIGIN + "/media/file.mp4"
    marker = ssm.build_auth_required_marker(
        origin=ORIGIN, method=ssm.SUPPORTED_METHOD, job_id="fj-abc123"
    )
    qid = (501, 9)
    monkeypatch.setattr(_bot, "queue_meta", {qid: dict(marker)}, raising=False)

    public_called = []
    direct_called = []

    async def _public_download(*_a, **_kw):
        public_called.append("download")
        raise AssertionError("public download must never run")

    async def _direct_http(*_a, **_kw):
        direct_called.append("direct")
        raise AssertionError("DirectHTTP must never run")

    monkeypatch.setattr("bot.utils.ytdlp_utils.download", _public_download)
    monkeypatch.setattr(Downloader, "_download_http_direct", _direct_http)

    async def _run():
        # 1) Simulate crash/restart: persisted marker exists, in-memory store is EMPTY.
        for height in (720, None):
            dl = Downloader(uri=url, folder=str(tmp_path))
            dl.queue_id = qid
            dl.yt_height = height
            res = await dl.start2("file.mp4", None, None, None)
            assert res is None
            assert dl.download_error == "authorization_required"

        # 2) DirectHTTP refuses auth-marked job directly.
        dl_dir = Downloader(uri=url, folder=str(tmp_path))
        dl_dir.queue_id = qid
        with pytest.raises(PermissionError) as dir_exc:
            await dl_dir._fetch_http(url, "file.mp4", None)
        assert str(dir_exc.value) == "authorization_required"

        # 3) Live session with yt_height=None STILL uses isolated ytdlp_utils.download, never DirectHTTP.
        created = ssm.source_sessions.create_session(
            origin=ORIGIN, cookie_export=_netscape(), ttl_seconds=300, job_id="fj-abc123"
        )
        ssm.source_sessions.bind_queue_job(
            created["session_id"], qid, expected_job_id="fj-abc123", expected_origin=ORIGIN
        )
        seen_kwargs = {}

        async def _auth_download(u, _t, h, **kw):
            seen_kwargs["url"] = u
            seen_kwargs["height"] = h
            seen_kwargs.update(kw)
            return str(tmp_path / "ok.mp4")

        monkeypatch.setattr("bot.utils.ytdlp_utils.download", _auth_download)
        dl_live = Downloader(uri=url, folder=str(tmp_path))
        dl_live.queue_id = qid
        dl_live.yt_height = None
        out = await dl_live.start2("file.mp4", None, None, None)
        assert out == str(tmp_path / "ok.mp4")
        assert seen_kwargs["authorized_session"] is not None
        assert seen_kwargs["on_meta"] is None
        assert seen_kwargs["public_mirror"] is False
        assert seen_kwargs["source_cover"] is False
        assert seen_kwargs["height"] == "best"

        # 4) After single-use consumption, retry STILL fails closed (never falls back to public/direct).
        monkeypatch.setattr("bot.utils.ytdlp_utils.download", _public_download)
        dl_retry = Downloader(uri=url, folder=str(tmp_path))
        dl_retry.queue_id = qid
        dl_retry.yt_height = None
        assert await dl_retry.start2("file.mp4", None, None, None) is None
        assert dl_retry.download_error == "authorization_required"

        # 5) Sticky revocation persists even WITHOUT queue_meta marker.
        qid2 = (502, 9)
        c2 = ssm.source_sessions.create_session(
            origin=ORIGIN, cookie_export=_netscape(), ttl_seconds=300, job_id="fj-sticky"
        )
        ssm.source_sessions.bind_queue_job(
            c2["session_id"], qid2, expected_job_id="fj-sticky", expected_origin=ORIGIN
        )
        ssm.source_sessions.revoke(c2["session_id"])
        for _ in range(2):
            dl_rev = Downloader(uri=url, folder=str(tmp_path))
            dl_rev.queue_id = qid2
            dl_rev.yt_height = None
            assert await dl_rev.start2("file.mp4", None, None, None) is None
            assert dl_rev.download_error == "session_revoked"

    asyncio.run(_run())
    assert not public_called
    assert not direct_called
    ssm.source_sessions.clear_all_for_test()


def test_transcode_download_skips_auto_retry_for_auth_required(monkeypatch):
    from bot.workers.auto import transcode as tc
    from bot.workers.auto import transcode_retry

    ssm.source_sessions.clear_all_for_test()
    qid = (601, 1)
    url = ORIGIN + "/v"
    marker = ssm.build_auth_required_marker(
        origin=ORIGIN, method=ssm.SUPPORTED_METHOD, job_id="fj-no-retry"
    )
    monkeypatch.setattr(_bot, "queue_meta", {qid: dict(marker)}, raising=False)
    monkeypatch.setattr(_bot, "failed_jobs", [], raising=False)
    monkeypatch.setattr(_bot, "quarantine", {}, raising=False)
    monkeypatch.setattr(tc, "persist_failed_jobs", lambda: True)

    # Even a transient network message MUST NOT enter auto-retry when auth marker is present.
    assert transcode_retry.download_retry_scope(
        "connection timed out", 1, "media.example", queue_meta=marker
    ) is None
    # Auth failure enum codes MUST NOT enter auto-retry even without queue_meta.
    for code in ssm.AUTH_FAILURE_CODES:
        assert transcode_retry.download_retry_scope(code, 1, "media.example") is None
    # Public unmarked transient failure still retries normally.
    assert transcode_retry.download_retry_scope(
        "connection timed out", 1, "media.example", queue_meta={}
    ) == "host:media.example"

    # Recording failure retains non-secret marker and persists AUTH_OR_POLICY / non-transient.
    entry = ["clip.mp4", "clip.mp4", [0, 0, ["yt-dlp", 720], 0, [True, url]]]
    rec = transcode_retry._record_failed_job(
        qid, "clip.mp4", "authorization_required", job_val=entry, err_type="DOWNLOAD"
    )
    assert rec is not None
    assert rec["category"] == "AUTH_OR_POLICY"
    assert rec["is_transient"] is False
    assert rec["recovery_category"] == "auth_or_policy"
    assert rec["queue_meta"][ssm.AUTH_REQUIRED_META_KEY] is True
    assert rec["queue_meta"][ssm.AUTH_REQUIRED_ORIGIN_KEY] == ORIGIN
    ssm.source_sessions.clear_all_for_test()


def test_disallowed_methods_bodies_and_cross_origin_307_redirect_blocked(monkeypatch):
    import http.client

    from yt_dlp.networking import Request as YdlRequest

    monkeypatch.setattr(ytdlp_worker, "authorize", lambda _u: None)
    profile = ssp.parse_exact_origin_profile(
        ORIGIN, _netscape(), now=time.time(), expires_at=time.time() + 300
    )
    guard = ytdlp_worker._AuthorizedTransportGuard(profile, ssp)

    # Reject disallowed methods
    for bad_method in ("POST", "PUT", "PATCH", "DELETE", "OPTIONS"):
        req = urllib.request.Request(ORIGIN + "/api", method=bad_method)
        with pytest.raises(PermissionError) as exc:
            guard.validate_request(req)
        assert str(exc.value) == "unauthorized_source"

    # Reject any request body (even empty b"") on GET/HEAD or yt_dlp.networking.Request
    for payload in (b"secret=1", b""):
        req = urllib.request.Request(ORIGIN + "/api", data=payload, method="GET")
        with pytest.raises(PermissionError) as exc:
            guard.validate_request(req)
        assert str(exc.value) == "unauthorized_source"
        yreq = YdlRequest(ORIGIN + "/api", data=payload, method="GET")
        with pytest.raises(PermissionError) as exc:
            guard.validate_request(yreq)
        assert str(exc.value) == "unauthorized_source"

    # Reject Transfer-Encoding and non-zero Content-Length
    te_req = urllib.request.Request(
        ORIGIN + "/api", headers={"Transfer-Encoding": "chunked"}, method="GET"
    )
    with pytest.raises(PermissionError):
        guard.validate_request(te_req)
    cl_req = urllib.request.Request(
        ORIGIN + "/api", headers={"Content-Length": "42"}, method="GET"
    )
    with pytest.raises(PermissionError):
        guard.validate_request(cl_req)

    # Allow clean GET and HEAD without body
    assert guard.validate_request(urllib.request.Request(ORIGIN + "/v", method="GET")) == "GET"
    assert guard.validate_request(urllib.request.Request(ORIGIN + "/v", method="HEAD")) == "HEAD"

    # Redirect handler closes fp and rejects POST/body on 307 redirect
    class _BaseRH:
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return urllib.request.Request(
                newurl, data=req.data, headers=dict(req.headers), method=req.get_method()
            )

    arh = ytdlp_worker._make_auth_redirect_handler(_BaseRH, guard)()
    closed = []

    class _FP:
        def close(self):
            closed.append(True)

    with pytest.raises(PermissionError):
        arh.redirect_request(
            urllib.request.Request(ORIGIN + "/a", data=b"body", method="POST"),
            _FP(),
            307,
            "Temporary Redirect",
            {},
            "https://cdn.example/b",
        )
    assert closed == [True]

    # Cross-origin 307 redirect on clean GET strips Cookie, Authorization, Referer, Origin and forwards no body
    redir = arh.redirect_request(
        urllib.request.Request(
            ORIGIN + "/a",
            headers={
                "Cookie": f"sid={COOKIE_VAL}",
                "Authorization": f"Bearer {STALE_AUTH}",
                "Referer": ORIGIN + "/private",
                "Origin": ORIGIN,
                "X-Auth-Token": "nope",
            },
            method="GET",
        ),
        _FP(),
        307,
        "Temporary Redirect",
        {},
        "https://cdn.example/b",
    )
    assert redir is not None
    assert redir.data is None
    assert redir.get_method() == "GET"
    hdr_dump = json.dumps(dict(redir.headers))
    assert COOKIE_VAL not in hdr_dump
    assert STALE_AUTH not in hdr_dump
    assert "Referer" not in redir.headers
    assert "Origin" not in redir.headers
    assert "X-Auth-Token" not in hdr_dump

    # GuardedDL.urlopen & checked_redirect enforce the same no-body/method guard
    GuardedDL = ytdlp_worker._make_guarded_cls(
        _BaseRH, UrllibRH, YoutubeDL, height_cap=720, mode="download", auth_guard=guard
    )
    ydl = GuardedDL({"quiet": True})
    with pytest.raises(PermissionError):
        ydl.urlopen(YdlRequest(ORIGIN + "/api", data=b"leak", method="POST"))
    prev_guard = ytdlp_worker._active_auth_guard
    ytdlp_worker._active_auth_guard = guard
    try:
        with pytest.raises(PermissionError):
            _BaseRH().redirect_request(
                urllib.request.Request(ORIGIN + "/a", data=b"leak", method="POST"),
                _FP(),
                307,
                "Temporary Redirect",
                {},
                "https://cdn.example/b",
            )
    finally:
        ytdlp_worker._active_auth_guard = prev_guard

    # HTTP handler do_open and _pooled_open refuse POST/body before opening a socket
    opened = []
    handler_cls = ytdlp_worker._make_keepalive_http_handler(
        urllib.request.HTTPSHandler,
        lambda *_a, **_kw: opened.append("sock"),
        ytdlp_worker._KeepAlivePool(),
        auth_guard=guard,
    )
    h = handler_cls()
    with pytest.raises(PermissionError):
        h.do_open(
            http.client.HTTPSConnection,
            urllib.request.Request(ORIGIN + "/x", data=b"leak", method="POST"),
        )
    with pytest.raises(PermissionError):
        h.https_open(urllib.request.Request(ORIGIN + "/x", data=b"leak", method="GET"))
    assert opened == []


@pytest.mark.parametrize("marker_key", ssm.AUTH_META_KEYS)
@pytest.mark.parametrize("malformed", [False, None, "", 0])
def test_partial_or_malformed_auth_marker_never_selects_public_mode(marker_key, malformed):
    marker = {marker_key: malformed}
    store = ssm.SourceSessionStore()
    assert not ssm.is_queue_meta_auth_required({"priority": 1})
    assert store.checkout_for_queue_job((900, 1), ORIGIN + "/video") is None
    assert ssm.is_queue_meta_auth_required(marker)
    with pytest.raises(ssm.SourceSessionError) as exc:
        store.checkout_for_queue_job(
            (900, 1),
            ORIGIN + "/video",
            auth_required=ssm.is_queue_meta_auth_required(marker),
            expected_origin=marker.get(ssm.AUTH_REQUIRED_ORIGIN_KEY),
            expected_method=marker.get(ssm.AUTH_REQUIRED_METHOD_KEY),
            expected_job_id=marker.get(ssm.AUTH_REQUIRED_JOB_KEY),
        )
    assert exc.value.code == "authorization_required"


@pytest.mark.parametrize("store", ["failed_jobs", "quarantine"])
def test_authorized_replay_retains_restricted_queue_on_unconfirmed_rollback(monkeypatch, store):
    from unittest.mock import AsyncMock
    from bot.workers.auto import transcode

    ssm.source_sessions.clear_all_for_test()
    monkeypatch.setenv(ALLOW_ENV, f"{ssm.SUPPORTED_METHOD}@{ORIGIN}")
    monkeypatch.setattr(_bot, "queue", {})
    monkeypatch.setattr(_bot, "queue_meta", {})
    monkeypatch.setattr(_bot, "quarantine", {})
    monkeypatch.setattr(_bot, "failed_jobs", [])
    monkeypatch.setattr(transcode.entime, "ind_pause", False)
    monkeypatch.setattr(transcode.entime, "time", 0)
    monkeypatch.setattr(transcode.entime, "msg", [])
    qid = (301, 9)
    url = ORIGIN + "/video/fixture"
    rec = {
        "queue_id": qid,
        "name": "fixture.mkv",
        "reason": "Authentication required (HTTP 401) — valid credentials or a public link",
        "err_type": "DOWNLOAD",
        "category": "AUTH_OR_POLICY",
        "timestamp": 1700000001.0,
        "queue_meta": {"priority": 1, "file_unique_id": "uid-fixture"},
        "job_entry": ["fixture.mkv", "fixture.mkv", [0, 0, ["yt-dlp", 720], 0, [True, url]]],
    }
    if store == "failed_jobs":
        _bot.failed_jobs.append(rec)
    else:
        stored = dict(rec, queue_id=list(qid), queue_id_is_tuple=True)
        _bot.quarantine[quarantine_utils.key(qid)] = {"count": 1, "held": True, "record": stored}
    save = AsyncMock(return_value=True)
    monkeypatch.setattr("bot.utils.db_utils.save2db", save)
    monkeypatch.setattr("bot.workers.handlers.queue.sync_active_queue_uids", lambda: None)
    monkeypatch.setattr("bot.utils.batch_utils.retry_needs_batch_selection", lambda *_: False)
    monkeypatch.setattr("bot.utils.web_subs.retry_metadata", lambda m: dict(m))

    async def ambiguous(*_a, **_kw):
        error = RuntimeError("MongoDB acknowledgement unconfirmed")
        error.config_rollback_unconfirmed = True
        raise error

    monkeypatch.setattr("bot.utils.backup_utils.change_config_locked", ambiguous)

    async def run():
        async with TestClient(TestServer(create_app(SECRET))) as client:
            csrf = {**AUTH, **CSRF, "Origin": str(client.make_url("/"))[:-1]}
            status = await (await client.get("/api/settings/source-sessions", headers=AUTH)).json()
            job = next(j for j in status["blocked_jobs"] if j["store"] == store)
            response = await client.post(
                "/api/settings/source-sessions/create", headers=csrf,
                json={"origin": ORIGIN, "job_id": job["id"], "store": store,
                      "ttl_seconds": 300, "cookie_export": _netscape().decode()},
            )
            assert response.status == 200
            sid = (await response.json())["session"]["session_id"]
            replay = await client.post(
                "/api/settings/source-sessions/replay", headers=csrf,
                json={"id": job["id"], "store": store, "session_id": sid,
                      "revision": job["revision"]},
            )
            assert replay.status == 503
            assert (await replay.json())["error"] == "replay_settlement_unconfirmed"
            assert qid in _bot.queue and transcode.entime.ind_pause
            assert _bot.queue_meta[qid][ssm.AUTH_REQUIRED_META_KEY] is True
            assert COOKIE_VAL not in json.dumps(_bot.queue_meta[qid])
            if store == "failed_jobs":
                assert _bot.failed_jobs == [rec]
            else:
                assert _bot.quarantine[quarantine_utils.key(qid)]["held"] is True
            with pytest.raises(ssm.SourceSessionError):
                ssm.source_sessions.checkout_for_queue_job(
                    qid, url, auth_required=True, expected_origin=ORIGIN,
                    expected_method=ssm.SUPPORTED_METHOD, expected_job_id=job["id"],
                )
            save.assert_awaited_once()

    try:
        asyncio.run(run())
    finally:
        ssm.source_sessions.clear_all_for_test()
