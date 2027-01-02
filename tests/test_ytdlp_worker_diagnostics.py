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
    assert len(events) == 1
    ev_type, ev_payload = events[0]
    assert ev_type == "error"
    assert ev_payload["code"] == "failed"
    assert ev_payload["message"] == "yt-dlp exited with status 2"
    assert ev_payload["stage"] == "resolve"
    assert ev_payload["stage_timings"]["resolve_ms"] >= 0.0
    assert "download_ms" not in ev_payload["stage_timings"]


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
        await yt._shielded_cleanup_worker(proc, None, stderr_task)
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
        assert "SYNTHETIC_WORKER_STDERR_TAIL" not in rendered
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
        assert "SYNTHETIC_WORKER_STDERR_TAIL" not in rendered
        assert "LEAK_COOKIE_1" not in rendered


# ---------------------------------------------------------------------------
# 4. YouTube / XVideos / XNXX compatibility regressions
# ---------------------------------------------------------------------------


async def test_normalize_url_scheme_and_validate_uppercase_scheme(monkeypatch):
    upper_xv = "Https://www.xvideos.com/video.kkabh4ea0/rebeca_linares_hardcore_facial"
    upper_mixed = "HTTP://example.com/Search-Video/eAE9==/End?Foo=Bar"
    assert (
        yt._normalize_url_scheme(upper_xv)
        == "https://www.xvideos.com/video.kkabh4ea0/rebeca_linares_hardcore_facial"
    )
    assert (
        worker._normalize_url_scheme(upper_mixed)
        == "http://example.com/Search-Video/eAE9==/End?Foo=Bar"
    )

    monkeypatch.setattr(yt, "resolve_and_validate_public_http_url", AsyncMock(return_value=upper_xv))
    monkeypatch.setattr(yt.importlib.util, "find_spec", lambda _: object())
    clean, quality = await yt.validate(upper_xv, "720")
    assert clean == "https://www.xvideos.com/video.kkabh4ea0/rebeca_linares_hardcore_facial"
    assert quality == 720

    sanitized = yt._sanitize_extracted_items(
        [{"url": upper_xv, "id": "kkabh4ea0", "extractor": "XVideos", "title": "Clip"}]
    )
    assert sanitized[0]["url"].startswith("https://")


def test_normalize_entry_prefers_canonical_webpage_url_over_signed_cdn():
    # Full video info dict (XVideos/XNXX style): expiring signed m3u8 in `url` must NOT win.
    full = worker._normalize_entry(
        {
            "id": "14cdjl52",
            "extractor": "XNXX",
            "title": "Sample",
            "webpage_url": "Https://www.xnxx.com/video-14cdjl52/sample_slug",
            "original_url": "https://www.xnxx.com/search-video/eAE9==/hash",
            "url": "https://hls-cdn77.xnxx-cdn.com/sig==,1798116907/hls-1080p.m3u8",
            "duration": 299,
        }
    )
    assert full["url"] == "https://www.xnxx.com/video-14cdjl52/sample_slug"

    # Full dict without webpage_url falls back to normalized original_url before signed `url`.
    fallback = worker._normalize_entry(
        {
            "id": "kkabh4ea0",
            "extractor": "XVideos",
            "original_url": "Https://www.xvideos.com/video.kkabh4ea0/slug",
            "url": "https://hls-cdn77.xvideos-cdn.com/sig==,123/hls-360p.m3u8",
        }
    )
    assert fallback["url"] == "https://www.xvideos.com/video.kkabh4ea0/slug"

    # Flat playlist entry (`_type: "url"`) still prefers `url` over a parent `webpage_url`.
    flat = worker._normalize_entry(
        {
            "_type": "url",
            "id": "abc123",
            "url": "https://www.youtube.com/watch?v=abc123",
            "webpage_url": "https://www.youtube.com/playlist?list=PL1",
            "ie_key": "Youtube",
        }
    )
    assert flat["url"] == "https://www.youtube.com/watch?v=abc123"


def test_extract_logger_captures_sanitized_detail_when_info_is_none(monkeypatch):
    events = []
    monkeypatch.setattr(worker, "emit_event", lambda t, p, blocking=True: events.append((t, p)) or True)

    class BotBlockedYDL:
        def __init__(self, opts):
            self.opts = opts

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def extract_info(self, url, download=False):
            self.opts["logger"].error(
                "ERROR: [youtube] aqz-KE-bpKQ: Sign in to confirm you're not a bot Cookie: sid=LEAK_YT"
            )

    with pytest.raises(SystemExit) as exc_info:
        worker._run_extract(BotBlockedYDL, {"url": "https://www.youtube.com/watch?v=aqz-KE-bpKQ"})
    assert exc_info.value.code == 1
    assert len(events) == 1
    etype, payload = events[0]
    assert etype == "error"
    assert payload["message"] == "No metadata returned for URL"
    assert "Sign in to confirm" in payload["detail"]
    assert "LEAK_YT" not in payload["detail"]


def test_progress_hook_tracks_hls_estimate_and_backfills_deferred_merge_meta(monkeypatch, tmp_path):
    events = []
    monkeypatch.setattr(worker, "emit_event", lambda t, p, blocking=True: events.append((t, p)) or True)
    monkeypatch.setattr(worker, "_PROGRESS_INTERVAL", 0.0)
    monkeypatch.chdir(tmp_path)

    (tmp_path / "media.f248.webm").write_bytes(b"V" * 16)
    (tmp_path / "media.f251.webm").write_bytes(b"A" * 16)

    class SplitDashYDL:
        def __init__(self, opts):
            self.opts = opts
            self.recorded_meta = {"id": "yt1", "extractor": "youtube", "title": "DASH", "height": 720}
            self.recorded_formats = []
            self.deferred_merge_files = [
                ("media.f251.webm", {"format_id": "251", "vcodec": "none", "acodec": "opus", "ext": "webm", "protocol": "https"}),
                ("media.f248.webm", {"format_id": "248", "vcodec": "vp9", "acodec": "none", "ext": "webm", "protocol": "https"}),
            ]

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def download(self, urls):
            hook = self.opts["progress_hooks"][0]
            # Audio finishes first with empty codec metadata (must be backfilled and sorted after video).
            hook({"status": "downloading", "filename": "media.f251.webm", "downloaded_bytes": 1000, "total_bytes_estimate": 8000})
            hook({"status": "downloading", "filename": "media.f251.webm", "downloaded_bytes": 2000, "total_bytes_estimate": 4000})
            hook({"status": "finished", "filename": "media.f251.webm", "downloaded_bytes": 2500, "total_bytes_estimate": 9000, "info_dict": {}})
            hook({"status": "finished", "filename": "media.f248.webm", "downloaded_bytes": 5000, "total_bytes_estimate": 15000, "info_dict": {}})
            return 0

    worker._run_download(SplitDashYDL, {"url": TEST_URL, "height": 720})
    progress_events = [p for t, p in events if t == "progress"]
    # Second downloading sample reflects revised 4000 estimate instead of sticky 8000 spike.
    assert progress_events[1]["total_bytes"] == 4000
    # Finished samples snap to exact downloaded sizes (2500, then 2500+5000=7500).
    assert progress_events[2]["downloaded_bytes"] == 2500
    assert progress_events[2]["total_bytes"] == 2500
    assert progress_events[3]["downloaded_bytes"] == 7500
    assert progress_events[3]["total_bytes"] == 7500

    result_event = next(p for t, p in events if t == "result")
    assert [f["path"] for f in result_event["files"]] == ["media.f248.webm", "media.f251.webm"]
    assert result_event["files"][0]["vcodec"] == "vp9"
    assert result_event["files"][1]["acodec"] == "opus"


async def test_youtube_dash_vp9_opus_merge_and_long_redirect_ssrf(tmp_path, monkeypatch):
    vp9 = tmp_path / "media.f248.webm"
    opus = tmp_path / "media.f251.webm"
    await asyncio.to_thread(
        subprocess.run,
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", "color=c=green:s=320x240:r=10:d=1",
            "-c:v", "libvpx-vp9", "-b:v", "0", "-crf", "40", "-deadline", "realtime", str(vp9),
        ],
        check=True,
    )
    await asyncio.to_thread(
        subprocess.run,
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
            "-c:a", "libopus", str(opus),
        ],
        check=True,
    )
    merged = await yt._merge_streams(
        [
            {"path": vp9.name, "vcodec": "vp9", "acodec": "none", "protocol": "https"},
            {"path": opus.name, "vcodec": "none", "acodec": "opus", "protocol": "https"},
        ],
        tmp_path,
        reserve=0,
    )
    profile = await yt.inspect_local_media(merged)
    assert profile["height"] == 240
    assert profile["vcodec"] == "vp9"
    assert any(a.get("codec_name") == "opus" for a in (profile.get("audio_tracks") or ()))

    # Redirect chain with long == path is authorized, while loopback redirect is blocked.
    authorized = []

    def _auth(u):
        authorized.append(u)
        if "127.0.0.1" in u:
            raise PermissionError("Destination blocked")

    monkeypatch.setattr(worker, "authorize", _auth)

    class StubRedirect:
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return newurl

    worker._make_guarded_cls(StubRedirect, object, type("B", (), {}), height_cap=720, mode="download")
    req = SimpleNamespace(full_url="https://www.xnxx.com/search-video/eAE9==/hash")
    assert StubRedirect().redirect_request(req, None, 302, "Found", {}, "/video-14cdjl52/slug") == "/video-14cdjl52/slug"
    assert authorized[-1] == "https://www.xnxx.com/video-14cdjl52/slug"
    with pytest.raises(PermissionError):
        StubRedirect().redirect_request(req, None, 302, "Found", {}, "http://127.0.0.1/secret")


async def test_spawn_worker_populates_filtered_extra_sys_path(tmp_path, monkeypatch):
    import os

    good_site = tmp_path / "good_site"
    good_site.mkdir()
    spec_site = tmp_path / "spec_site"
    (spec_site / "yt_dlp").mkdir(parents=True)
    (spec_site / "yt_dlp" / "__init__.py").write_text("", encoding="utf-8")
    cwd_dir = tmp_path / "download_cwd"
    cwd_sub = cwd_dir / "nested"
    cwd_sub.mkdir(parents=True)
    missing_dir = tmp_path / "does_not_exist"

    monkeypatch.setattr(
        yt.site,
        "getsitepackages",
        lambda: [
            str(good_site),
            "",
            "relative/site-packages",
            str(cwd_dir),
            str(cwd_sub),
            str(missing_dir),
            str(good_site),
        ],
    )
    monkeypatch.setattr(
        yt.importlib.util,
        "find_spec",
        lambda name: SimpleNamespace(
            submodule_search_locations=[str(spec_site / "yt_dlp")],
            origin=str(spec_site / "yt_dlp" / "__init__.py"),
        )
        if name == "yt_dlp"
        else None,
    )

    captured = {}

    class FakeStdin:
        def __init__(self):
            self.buf = b""

        def write(self, data):
            self.buf += data

        async def drain(self):
            return None

    async def _fake_exec(*args, **kwargs):
        proc = SimpleNamespace(stdin=FakeStdin(), stdout=None, stderr=None, returncode=0)
        captured["args"] = args
        captured["kwargs"] = kwargs
        captured["proc"] = proc
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)
    orig_payload = {"mode": "extract", "url": TEST_URL}
    await yt._spawn_worker(str(cwd_dir), orig_payload)

    assert "extra_sys_path" not in orig_payload
    assert "-I" in captured["args"]
    assert captured["kwargs"]["env"] == {"PATH": os.defpath, "HOME": str(cwd_dir)}
    sent = json.loads(captured["proc"].stdin.buf.decode("utf-8"))
    assert sent["extra_sys_path"] == [str(good_site), str(spec_site)]

    # Explicit caller-supplied extra_sys_path is preserved as-is.
    await yt._spawn_worker(str(cwd_dir), {"mode": "extract", "url": TEST_URL, "extra_sys_path": [str(good_site)]})
    sent_override = json.loads(captured["proc"].stdin.buf.decode("utf-8"))
    assert sent_override["extra_sys_path"] == [str(good_site)]


def test_worker_isolated_imports_only_from_extra_sys_path_and_blocks_cwd(tmp_path):
    import os

    cwd_dir = tmp_path / "untrusted_cwd"
    cwd_dir.mkdir()
    # Decoy module in cwd must never be imported even when passed in extra_sys_path.
    (cwd_dir / "yt_dlp.py").write_text("raise RuntimeError('HIJACKED_FROM_CWD')\n", encoding="utf-8")

    custom_site = tmp_path / "fedora_local_site"
    pkg = custom_site / "yt_dlp"
    (pkg / "networking").mkdir(parents=True)
    (pkg / "postprocessor").mkdir(parents=True)
    (pkg / "extractor").mkdir(parents=True)
    (pkg / "__init__.py").write_text(
        "class YoutubeDL:\n"
        "    def __init__(self, opts):\n"
        "        self.params = opts\n"
        "        self._ies = {}\n"
        "        self._ies_instances = {}\n"
        "    def __enter__(self):\n"
        "        return self\n"
        "    def __exit__(self, *args):\n"
        "        return False\n"
        "    def extract_info(self, url, download=False):\n"
        "        return {'id': 'probe1', 'title': 'Isolated OK', 'extractor': 'custom_site_probe', 'webpage_url': url, 'ie_key': 'Probe'}\n",
        encoding="utf-8",
    )
    (pkg / "YoutubeDL.py").write_text("FFmpegMergerPP = object\n", encoding="utf-8")
    (pkg / "utils.py").write_text(
        "class DownloadError(Exception): pass\n"
        "class UnsupportedError(Exception): pass\n"
        "class ExtractorError(Exception): pass\n",
        encoding="utf-8",
    )
    (pkg / "networking" / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "networking" / "exceptions.py").write_text("class HTTPError(Exception): pass\n", encoding="utf-8")
    (pkg / "networking" / "_urllib.py").write_text(
        "class RedirectHandler:\n"
        "    def redirect_request(self, req, fp, code, msg, headers, newurl): return newurl\n"
        "class UrllibRH: pass\n",
        encoding="utf-8",
    )
    (pkg / "postprocessor" / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "postprocessor" / "ffmpeg.py").write_text(
        "class FFmpegPostProcessor: pass\n"
        "class FFmpegMergerPP(FFmpegPostProcessor): pass\n",
        encoding="utf-8",
    )
    (pkg / "extractor" / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "extractor" / "common.py").write_text(
        "class InfoExtractor:\n"
        "    def __init__(self, downloader=None): self._downloader = downloader\n"
        "    @classmethod\n"
        "    def ie_key(cls): return cls.__name__[:-2] if cls.__name__.endswith('IE') else cls.__name__\n"
        "    def set_downloader(self, downloader): self._downloader = downloader\n",
        encoding="utf-8",
    )

    worker_path = str(Path(worker.__file__).absolute())
    # -I -S strips all system/pyenv site-packages, simulating Fedora 42 excluding /usr/local/lib/... under -I.
    payload = {
        "mode": "extract",
        "url": TEST_URL,
        "extra_sys_path": [str(cwd_dir), "relative/bad", str(custom_site)],
    }
    proc = subprocess.run(
        [sys.executable, "-I", "-S", worker_path],
        input=(json.dumps(payload) + "\n").encode("utf-8"),
        capture_output=True,
        cwd=str(cwd_dir),
        env={"PATH": os.defpath, "HOME": str(cwd_dir)},
        check=False,
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="replace") + proc.stdout.decode("utf-8", errors="replace")
    lines = [ln for ln in proc.stdout.decode("utf-8", errors="replace").splitlines() if ln.strip()]
    event = json.loads(lines[-1])
    assert event["type"] == "result"
    assert event["extractor"] == "custom_site_probe"
    assert event["items"][0]["id"] == "probe1"

    # Without extra_sys_path under -I -S, importing yt_dlp fails cleanly with ModuleNotFoundError.
    proc_no_path = subprocess.run(
        [sys.executable, "-I", "-S", worker_path],
        input=(json.dumps({"mode": "extract", "url": TEST_URL}) + "\n").encode("utf-8"),
        capture_output=True,
        cwd=str(cwd_dir),
        env={"PATH": os.defpath, "HOME": str(cwd_dir)},
        check=False,
    )
    assert proc_no_path.returncode == 1
    err_event = json.loads(proc_no_path.stdout.decode("utf-8", errors="replace").splitlines()[-1])
    assert err_event["type"] == "error"
    assert "ModuleNotFoundError" in err_event["detail"]




@pytest.mark.parametrize("download", [False, True])
async def test_cancel_during_scratch_creation_reclaims_directory(tmp_path, monkeypatch, download):
    import tempfile
    import threading
    from pathlib import Path

    entered, release = threading.Event(), threading.Event()
    original = tempfile.mkdtemp
    created = []

    def allocate(*args, **kwargs):
        directory = Path(original(dir=tmp_path, prefix="owned-"))
        created.append(directory)
        entered.set()
        assert release.wait(3)
        return str(directory)

    monkeypatch.setattr(tempfile, "mkdtemp", allocate)
    monkeypatch.setattr(yt, "resolve_and_validate_public_http_url", AsyncMock(return_value=TEST_URL))
    monkeypatch.setattr(yt.importlib.util, "find_spec", lambda _: object())
    fn = yt.download(TEST_URL, str(tmp_path / "video.mp4")) if download else yt.extract_collection(TEST_URL)
    task = asyncio.create_task(fn)
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        task.cancel()
        await asyncio.sleep(0)
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert created and not created[0].exists()


@pytest.mark.parametrize("message,status,category", [
    ("HTTP Error 429: /george.mp4", None, "rate_limited"),
    ("HTTP Error 403: clip 4291.mp4", None, "forbidden"),
    ("not available in your country", None, "geo_blocked"),
    ("too many requests", 403, "forbidden"),
])
def test_media_error_status_and_geo_boundaries(message, status, category):
    from bot.utils.media_registry import classify_media_error

    kwargs = {} if status is None else {"http_status": status}
    assert classify_media_error(message, **kwargs)["category"] == category


async def test_zero_byte_update_preserves_first_byte_grace(tmp_path, monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(yt, "_progress_clock", lambda: clock[0], raising=False)
    monkeypatch.setattr(yt, "validate", AsyncMock(return_value=(TEST_URL, "best")))
    monkeypatch.setattr(yt, "_guard", AsyncMock())
    monkeypatch.setattr(yt, "_spawn_worker", AsyncMock(return_value=None))
    progress = []
    reached_first_byte = []

    async def authorize(proc, *, on_progress, on_result, on_error):
        on_progress({"downloaded_bytes": 0})
        clock[0] += 15
        await asyncio.sleep(.1)
        reached_first_byte.append(True)
        on_progress({"downloaded_bytes": 500})
        on_error({"message": "synthetic end of test"})
        return 1

    monkeypatch.setattr(yt, "_authorize", authorize)
    with pytest.raises(RuntimeError, match="yt-dlp failed to fetch media"):
        await yt.download(TEST_URL, tmp_path / "out.mp4", stall_timeout=.1, on_progress=progress.append)
    assert reached_first_byte == [True]
    assert [row["downloaded_bytes"] for row in progress] == [0, 500]
