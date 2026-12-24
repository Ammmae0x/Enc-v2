"""Offline regression tests for yt-dlp worker ALPN 410 retry, stderr draining, and structured error reporting."""

from __future__ import annotations

import asyncio
import io
import json
import logging
import ssl
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from bot.utils import ytdlp_utils as yt
from bot.utils import ytdlp_worker as worker

TEST_URL = "https://93.184.216.34/video"


# ---------------------------------------------------------------------------
# 1. ALPN http/1.1 HTTP 410 retry & strict TLS verification
# ---------------------------------------------------------------------------


def test_no_alpn_ssl_context_keeps_strict_verification():
    handler = SimpleNamespace(
        verify=True,
        legacy_ssl_support=False,
        prefer_system_certs=False,
        _client_cert={},
    )
    ctx = worker._build_no_alpn_ssl_context(handler)
    assert ctx.check_hostname is True
    assert ctx.verify_mode == ssl.CERT_REQUIRED
    assert ctx.minimum_version == ssl.TLSVersion.TLSv1_2


def test_no_alpn_retry_urllib_rh_retries_410_caches_host_and_skips_post():
    yt_dlp = pytest.importorskip("yt_dlp")
    from yt_dlp.networking._urllib import UrllibRH
    from yt_dlp.networking.exceptions import HTTPError as YdlHTTPError

    calls = []
    closed = []

    class FakeResp:
        def __init__(self, status):
            self.status = status
            self.reason = "Gone" if status == 410 else "OK"
            self.headers = {}
            self.url = "https://example.test/v"

        def close(self):
            closed.append(self.status)

    class StubBaseRH:
        RH_KEY = "Urllib"
        RH_NAME = "urllib"

        def __init__(self, **kwargs):
            self.verify = True
            self.legacy_ssl_support = False
            self.prefer_system_certs = False
            self._client_cert = {}
            self.instances = []

        def _make_sslcontext(self, legacy_ssl_support=None):
            return "alpn-ctx"

        def _create_instance(self, proxies, cookiejar, legacy_ssl_support=None):
            return (proxies, cookiejar, legacy_ssl_support, self._make_sslcontext(legacy_ssl_support))

        def _get_instance(self, **kwargs):
            self.instances.append(dict(kwargs))
            return kwargs

        def _send(self, request):
            no_alpn = bool(getattr(self._tls, "no_alpn", False))
            calls.append((request.url, request.method, no_alpn))
            if request.url.startswith(("https://waf.test/", "https://post-waf.test/")) and not no_alpn:
                raise YdlHTTPError(FakeResp(410))
            if request.url.startswith("https://gone.test/"):
                raise YdlHTTPError(FakeResp(410))
            return FakeResp(200)

    wrapped_cls = worker._make_no_alpn_urllib_rh(StubBaseRH)
    rh = wrapped_cls()
    assert rh.RH_KEY == UrllibRH.RH_KEY
    assert rh.RH_NAME == UrllibRH.RH_NAME

    # First HTTPS GET to waf.test hits 410 with ALPN, closes response, retries without ALPN, succeeds & caches host.
    res = rh._send(SimpleNamespace(url="https://waf.test/page", method="GET", data=None))
    assert res.status == 200
    assert closed == [410]
    assert calls == [
        ("https://waf.test/page", "GET", False),
        ("https://waf.test/page", "GET", True),
    ]

    # Second HTTPS GET to the same host goes straight to no_alpn=True without a 410 round-trip.
    calls.clear()
    res2 = rh._send(SimpleNamespace(url="https://waf.test/seg1.ts", method="GET", data=None))
    assert res2.status == 200
    assert calls == [("https://waf.test/seg1.ts", "GET", True)]

    # Genuine 410 (retry also returns 410) is re-raised and NOT cached.
    calls.clear()
    with pytest.raises(YdlHTTPError) as exc_info:
        rh._send(SimpleNamespace(url="https://gone.test/deleted", method="GET", data=None))
    assert exc_info.value.status == 410
    assert "gone.test" not in rh._no_alpn_hosts
    assert calls == [
        ("https://gone.test/deleted", "GET", False),
        ("https://gone.test/deleted", "GET", True),
    ]

    # Non-idempotent POST on an uncached host is never retried.
    calls.clear()
    with pytest.raises(YdlHTTPError):
        rh._send(SimpleNamespace(url="https://post-waf.test/submit", method="POST", data=b"x=1"))
    assert calls == [("https://post-waf.test/submit", "POST", False)]

    # Real UrllibRH subclassing builds distinct opener instances for ALPN vs no-ALPN.
    real_wrapped = worker._make_no_alpn_urllib_rh(UrllibRH)
    assert issubclass(real_wrapped, UrllibRH)
    real_rh = real_wrapped(logger=logging.getLogger("test"))
    alpn_opener = real_rh._get_instance(proxies={}, cookiejar=None)
    real_rh._tls.no_alpn = True
    try:
        no_alpn_opener = real_rh._get_instance(proxies={}, cookiejar=None)
    finally:
        real_rh._tls.no_alpn = False
    assert alpn_opener is not no_alpn_opener
    assert yt_dlp is not None


def test_redirect_handler_wrapped_once_and_authorizes(monkeypatch):
    authorized = []
    monkeypatch.setattr(worker, "authorize", lambda u: authorized.append(u))

    class StubRedirect:
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return newurl

    class StubBase:
        pass

    worker._make_guarded_cls(StubRedirect, object, StubBase, height_cap=None, mode="download")
    first_fn = StubRedirect.redirect_request
    worker._make_guarded_cls(StubRedirect, object, StubBase, height_cap=720, mode="download")
    assert StubRedirect.redirect_request is first_fn

    req = SimpleNamespace(full_url="https://example.com/start")
    out = StubRedirect().redirect_request(req, None, 302, "Found", {}, "/next")
    assert out == "/next"
    assert authorized == ["https://example.com/next"]


# ---------------------------------------------------------------------------
# 2. Worker structured error emission & scrubbing
# ---------------------------------------------------------------------------


def test_worker_subprocess_malformed_json_emits_structured_error(tmp_path):
    worker_path = str(Path(worker.__file__).absolute())
    proc = subprocess.run(
        [sys.executable, "-I", worker_path],
        input=b"not-valid-json\n",
        capture_output=True,
        cwd=str(tmp_path),
        check=False,
    )
    assert proc.returncode == 1
    lines = [ln for ln in proc.stdout.decode("utf-8", errors="replace").splitlines() if ln.strip()]
    assert lines
    payload = json.loads(lines[-1])
    assert payload["type"] == "error"
    assert payload["code"] == "failed"
    assert payload["message"] == "yt-dlp worker crashed"
    assert "JSONDecodeError" in payload["detail"]
    assert len(payload["detail"]) <= 300


def test_worker_nonzero_download_retcode_emits_error(monkeypatch):
    events = []
    monkeypatch.setattr(worker, "emit_event", lambda t, p, blocking=True: events.append((t, p)) or True)

    class FailingYDL:
        def __init__(self, opts):
            self.opts = opts

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def download(self, urls):
            return 2

    with pytest.raises(SystemExit) as exc_info:
        worker._run_download(FailingYDL, {"url": TEST_URL, "height": "best"})
    assert exc_info.value.code == 1
    assert events == [
        ("error", {"code": "failed", "message": "yt-dlp exited with status 2"}),
    ]


def test_worker_main_download_error_attaches_sanitized_detail(monkeypatch):
    yt_dlp = pytest.importorskip("yt_dlp")
    events = []
    monkeypatch.setattr(worker, "emit_event", lambda t, p, blocking=True: events.append((t, p)) or True)
    monkeypatch.setattr(worker, "_install_parent_deferred_merger", lambda: None)
    monkeypatch.setattr(worker.sys, "addaudithook", lambda _fn: None)
    monkeypatch.setattr(
        worker.sys,
        "stdin",
        io.StringIO(json.dumps({"mode": "download", "url": TEST_URL, "height": "best"}) + "\n"),
    )
    raw_err = (
        "\x1b[0;31mERROR:\x1b[0m [PornHub] 66898a5987a66: geo restriction\n"
        "Cookie: sessionid=SUPER_COOKIE_VAL; ph_token=OTHER_COOKIE\n"
        "Authorization: Bearer TOP_SECRET_JWT_12345\n"
        "X-Auth-Token: HEADER_SECRET_999\n"
        "https://cdn.example.com/v.mp4?viewkey=66898a5987a66&token=URL_SECRET_777&sig=SIG_888 "
        "bot=123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw "
        + ("Z" * 400)
    )

    def _raise_dl(_cls, _cfg):
        raise yt_dlp.utils.DownloadError(raw_err)

    monkeypatch.setattr(worker, "_run_download", _raise_dl)
    with pytest.raises(SystemExit) as exc_info:
        worker.main()
    assert exc_info.value.code == 1
    assert len(events) == 1
    etype, payload = events[0]
    assert etype == "error"
    assert payload["code"] == "failed"
    assert payload["message"] == "yt-dlp failed to fetch media"
    detail = payload["detail"]
    assert "\n" not in detail and "\x1b" not in detail
    assert len(detail) <= 300
    assert "geo restriction" in detail
    assert "viewkey=66898a5987a66" in detail
    for secret in (
        "SUPER_COOKIE_VAL",
        "OTHER_COOKIE",
        "TOP_SECRET_JWT_12345",
        "HEADER_SECRET_999",
        "URL_SECRET_777",
        "SIG_888",
        "AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw",
    ):
        assert secret not in detail


def test_worker_main_uncaught_runtime_error_emits_crash_event(monkeypatch):
    pytest.importorskip("yt_dlp")
    events = []
    monkeypatch.setattr(worker, "emit_event", lambda t, p, blocking=True: events.append((t, p)) or True)
    monkeypatch.setattr(worker, "_install_parent_deferred_merger", lambda: None)
    monkeypatch.setattr(worker.sys, "addaudithook", lambda _fn: None)
    monkeypatch.setattr(
        worker.sys,
        "stdin",
        io.StringIO(json.dumps({"mode": "download", "url": TEST_URL, "height": "best"}) + "\n"),
    )

    def _boom(_cls, _cfg):
        raise RuntimeError("unexpected boom {'Cookie': 'DICT_COOKIE_SECRET'}")

    monkeypatch.setattr(worker, "_run_download", _boom)
    with pytest.raises(SystemExit) as exc_info:
        worker.main()
    assert exc_info.value.code == 1
    etype, payload = events[0]
    assert etype == "error"
    assert payload["code"] == "failed"
    assert payload["message"] == "yt-dlp worker crashed"
    assert "RuntimeError: unexpected boom" in payload["detail"]
    assert "DICT_COOKIE_SECRET" not in payload["detail"]


# ---------------------------------------------------------------------------
# 3. Parent stderr pipe draining, deadlock safety & structured scrubbed logging
# ---------------------------------------------------------------------------


async def test_spawn_worker_pipes_stderr_and_drains_cleanly(tmp_path):
    proc = await yt._spawn_worker(str(tmp_path), {"mode": "download", "url": TEST_URL})
    try:
        assert proc.stderr is not None
        stderr_task = asyncio.create_task(yt._drain_stderr(proc.stderr))
        await yt._shielded_cleanup_worker(proc, None, str(tmp_path), stderr_task)
        assert stderr_task.done()
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()


async def test_download_and_extract_drain_noisy_stderr_and_log_scrubbed(monkeypatch, tmp_path):
    monkeypatch.setattr(yt, "resolve_and_validate_public_http_url", AsyncMock(return_value=TEST_URL))
    monkeypatch.setattr(yt.importlib.util, "find_spec", lambda _: object())
    monkeypatch.setattr(yt, "_guard", AsyncMock(return_value=None))

    noisy_worker_code = (
        "import json, sys\n"
        "_ = sys.stdin.readline()\n"
        "sys.stderr.write('N' * 130000 + '\\n')\n"
        "sys.stderr.write('Cookie: sid=LEAK_COOKIE_1; foo=bar\\n')\n"
        "sys.stderr.write('Authorization: Bearer LEAK_BEARER_2\\n')\n"
        "sys.stderr.write('X-Auth-Token: LEAK_XAUTH_3\\n')\n"
        "sys.stderr.write('SYNTHETIC_WORKER_STDERR_TAIL token=LEAK_QS_4\\n')\n"
        "sys.stderr.flush()\n"
        "print(json.dumps({'type': 'error', 'code': 'failed', 'message': 'yt-dlp failed to fetch media', "
        "'detail': 'ERROR: boom Cookie: LEAK_DETAIL_COOKIE_5'}), flush=True)\n"
        "sys.exit(1)\n"
    )

    async def _fake_spawn(folder, payload):
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            noisy_worker_code,
            cwd=folder,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        proc.stdin.write((json.dumps(payload) + "\n").encode())
        await proc.stdin.drain()
        return proc

    monkeypatch.setattr(yt, "_spawn_worker", _fake_spawn)

    with patch.object(yt.LOGS, "error") as log_err:
        with pytest.raises(RuntimeError, match="yt-dlp failed to fetch media"):
            await asyncio.wait_for(
                yt.download(TEST_URL, tmp_path / "out.mkv", height="best"),
                timeout=10.0,
            )
        log_err.assert_called_once()
        rendered = log_err.call_args.args[0] % log_err.call_args.args[1:]
        assert "download worker failed" in rendered
        assert "rc=1" in rendered
        assert "code=failed" in rendered
        assert "SYNTHETIC_WORKER_STDERR_TAIL" in rendered
        for secret in (
            "LEAK_COOKIE_1",
            "LEAK_BEARER_2",
            "LEAK_XAUTH_3",
            "LEAK_QS_4",
            "LEAK_DETAIL_COOKIE_5",
        ):
            assert secret not in rendered

    with patch.object(yt.LOGS, "error") as log_err:
        with pytest.raises(RuntimeError, match="yt-dlp failed to fetch media"):
            await asyncio.wait_for(yt.extract_collection(TEST_URL), timeout=10.0)
        log_err.assert_called_once()
        rendered = log_err.call_args.args[0] % log_err.call_args.args[1:]
        assert "extract worker failed" in rendered
        assert "rc=1" in rendered
        assert "SYNTHETIC_WORKER_STDERR_TAIL" in rendered
        assert "LEAK_COOKIE_1" not in rendered
