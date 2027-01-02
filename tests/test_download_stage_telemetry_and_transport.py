"""Regression tests for PR 2: stage telemetry, Retry-After parsing, O_NOFOLLOW, MIME/resume hardening, and structured error propagation."""

from __future__ import annotations

import email.utils
import json
import os
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import aiohttp
import pytest
from multidict import CIMultiDict
from yarl import URL

from bot.utils import host_telemetry, ytdlp_utils, ytdlp_worker
from bot.web import intake_uploads
from bot.workers.auto import transcode_retry as tr
from bot.workers.downloaders import download as dl_facade, download_direct, download_ytdlp


def test_host_telemetry_stage_metadata_privacy_and_cooldown_defer_isolation():
    host_telemetry.clear_host_telemetry()
    try:
        host_telemetry.record_download_event(
            "https://cdn.example.test/secret.mp4?token=TOPSECRET",
            ok=True,
            speed_mbs=10.0,
            size_mb=20.0,
            mode="yt-dlp",
            extractor="Example:Player",
            http_status=200,
            stage="complete",
            duration_ms=250.4,
            session_state="public",
        )
        host_telemetry.record_download_event(
            "cdn.example.test",
            ok=False,
            mode="yt-dlp",
            error_category="rate_limited",
            extractor="https://leak.example/?tok=SECRET2",
            http_status=429,
            stage="cooldown_defer",
            retry_reason="host_cooldown",
            session_state="public",
        )
        host_telemetry.record_download_event(
            "cdn.example.test",
            ok=False,
            mode="yt-dlp",
            error_category="timeout",
            stage="backoff",
            duration_ms=1000.0,
            retry_reason="stall_retry",
            session_state="bogus_state",
        )
        snap = host_telemetry.get_host_health_snapshot()
        raw = json.dumps(snap)
        assert "TOPSECRET" not in raw
        assert "SECRET2" not in raw
        assert "leak.example" not in raw
        assert "bogus_state" not in raw

        row = next(h for h in snap["hosts"] if h["host"] == "cdn.example.test")
        # Cooldown defers and backoff retries must not inflate transfer attempts or lower success rate.
        assert row["attempts"] == 1
        assert row["success_count"] == 1
        assert row["success_rate_pct"] == 100.0
        assert row["deferred_count"] == 1
        assert row["error_counts"] == {}
        assert snap["error_category_counts"] == {}
        assert snap["extractor_counts"] == {"example:player": 1}
        assert snap["http_status_counts"] == {"200": 1, "429": 1}
        assert snap["stage_summary"]["complete"]["avg_ms"] == 250.4
        assert snap["stage_summary"]["cooldown_defer"]["count"] == 1
        assert snap["stage_summary"]["backoff"]["max_ms"] == 1000.0
    finally:
        host_telemetry.clear_host_telemetry()


def test_ytdlp_worker_telemetry_helpers_sanitize_extractor_and_timings():
    assert ytdlp_worker._sanitize_extractor_id("Generic:Embed") == "generic:embed"
    assert ytdlp_worker._sanitize_extractor_id("https://example.test/?token=x") == ""
    assert ytdlp_worker._extract_error_extractor_id("ERROR: [Example:V2] vid123: boom") == "example:v2"
    assert ytdlp_worker._extract_error_extractor_id("plain error") == ""

    ytdlp_worker._worker_telemetry.update(
        {"dl_start_ts": 10.0, "resolve_done_ts": 10.25, "dl_end_ts": 11.75}
    )
    timings = ytdlp_worker._build_worker_stage_timings()
    assert timings == {"resolve_ms": 250.0, "download_ms": 1500.0}


def test_ytdlp_worker_ranged_http_uses_nofollow_and_parses_http_date_retry_after(tmp_path):
    target = tmp_path / "media.mp4"
    info = {"url": "https://cdn.example.test/video.mp4", "http_headers": {}}
    future_date = email.utils.formatdate(time.time() + 2.5, usegmt=True)

    open_flags_seen: list[int] = []
    real_open = os.open

    def _spy_open(path, flags, *args, **kwargs):
        if str(path).endswith(".part"):
            open_flags_seen.append(flags)
        return real_open(path, flags, *args, **kwargs)

    class _Resp429:
        status = 429
        headers = {"Retry-After": future_date}

        def read(self, n=-1):
            return b""

        def close(self):
            return None

    class _ProbeResp:
        status = 206
        url = info["url"]
        headers = {
            "Content-Range": f"bytes 0-0/{12 << 20}",
            "Content-Encoding": "identity",
            "ETag": '"v1"',
            "Content-Type": "video/mp4",
        }

        def read(self, n=-1):
            return b"x"

        def close(self):
            return None

    calls = [0]

    class _DummyYdl:
        _range_connections = 2
        _range_threshold_bytes = 8 << 20
        _range_reserve = 0
        _range_buffer_size = 65536
        _progress_hooks = ()

        def urlopen(self, req):
            calls[0] += 1
            if calls[0] == 1:
                return _ProbeResp()
            return _Resp429()

    slept: list[float] = []
    ydl = _DummyYdl()
    orig_cwd = os.getcwd()
    os.chdir(tmp_path)
    try:
        with (
            patch.object(ytdlp_worker.os, "open", side_effect=_spy_open),
            patch.object(ytdlp_worker.time, "sleep", side_effect=slept.append),
        ):
            res = ytdlp_worker._download_ranged_http(
                ydl,
                str(target),
                info,
                range_connections=2,
                threshold_bytes=8 << 20,
                buffer_size=65536,
                reserve=0,
            )
    finally:
        os.chdir(orig_cwd)

    assert res is None
    assert getattr(ydl, "_last_ranged_throttled", False) is True
    assert slept and 1.0 <= slept[0] <= 3.5
    if hasattr(os, "O_NOFOLLOW"):
        assert open_flags_seen and all(f & os.O_NOFOLLOW for f in open_flags_seen)


def test_ytdlp_worker_ranged_http_parses_float_retry_after_on_ydl_http_error(tmp_path):
    target = tmp_path / "media2.mp4"
    info = {"url": "https://cdn.example.test/video2.mp4", "http_headers": {}}

    class _ProbeResp:
        status = 206
        url = info["url"]
        headers = {
            "Content-Range": f"bytes 0-0/{12 << 20}",
            "Content-Encoding": "identity",
            "ETag": '"v2"',
            "Content-Type": "video/mp4",
        }

        def read(self, n=-1):
            return b"x"

        def close(self):
            return None

    class _ErrResp:
        headers = {"Retry-After": "1.75"}

        def close(self):
            return None

    calls = [0]

    class _DummyYdl:
        _range_connections = 2
        _range_threshold_bytes = 8 << 20
        _range_reserve = 0
        _range_buffer_size = 65536
        _progress_hooks = ()

        def urlopen(self, req):
            calls[0] += 1
            if calls[0] == 1:
                return _ProbeResp()
            from yt_dlp.networking.exceptions import HTTPError as YdlHTTPError

            err = YdlHTTPError(
                SimpleNamespace(
                    status=503,
                    reason="Service Unavailable",
                    url=info["url"],
                    headers={"Retry-After": "1.75"},
                    close=lambda: None,
                )
            )
            err.response = _ErrResp()
            raise err

    slept: list[float] = []
    ydl = _DummyYdl()
    orig_cwd = os.getcwd()
    os.chdir(tmp_path)
    try:
        with patch.object(ytdlp_worker.time, "sleep", side_effect=slept.append):
            res = ytdlp_worker._download_ranged_http(
                ydl,
                str(target),
                info,
                range_connections=2,
                threshold_bytes=8 << 20,
                buffer_size=65536,
                reserve=0,
            )
    finally:
        os.chdir(orig_cwd)

    assert res is None
    assert slept and abs(slept[0] - 1.75) < 0.05


def test_is_retryable_token_error_tightened_against_generic_403():
    assert ytdlp_utils._is_retryable_token_error({"code": "failed", "message": "HTTP Error 403: Forbidden"}) is False
    assert ytdlp_utils._is_retryable_token_error({"code": "failed", "message": "403 Forbidden"}) is False
    assert ytdlp_utils._is_retryable_token_error({"code": "failed", "message": "HTTP Error 410: Gone"}) is False
    assert ytdlp_utils._is_retryable_token_error({"code": "failed", "message": "signature expired"}) is True
    assert ytdlp_utils._is_retryable_token_error({"code": "failed", "message": "token has expired"}) is True
    assert ytdlp_utils._is_retryable_token_error({"code": "failed", "message": "presigned url expired"}) is True
    assert ytdlp_utils._is_retryable_token_error({"code": "failed", "message": "Request has expired (X-Amz-Expires)"}) is True


def test_public_worker_error_preserves_sanitized_extractor_and_stage_timings():
    err = ytdlp_utils._public_worker_error(
        {"category": "rate_limited", "summary": "Rate limited"},
        {
            "http_status": 429,
            "retry_after": "15",
            "extractor": "ExampleIE",
            "stage_timings": {"resolve_ms": 120.5, "download_ms": -1, "bogus": 999},
        },
    )
    assert err.extractor == "exampleie"
    assert err.stage_timings == {"resolve_ms": 120.5}
    assert err.http_status == 429
    assert err.headers == {"Retry-After": "15"}

    bad = ytdlp_utils._public_worker_error(
        {"category": "failed", "summary": "failed"},
        {"extractor": "https://secret.example/?token=abc"},
    )
    assert not hasattr(bad, "extractor")


class _FakeStreamContent:
    def __init__(self, chunks, fail_after=None):
        self._chunks = list(chunks)
        self._fail_after = fail_after

    async def iter_chunked(self, size):
        for idx, chunk in enumerate(self._chunks):
            if self._fail_after is not None and idx == self._fail_after:
                raise aiohttp.ServerDisconnectedError("dropped")
            yield chunk


class _FakeResp:
    def __init__(self, status, headers, chunks=(), fail_after=None, reason=""):
        self.status = status
        self.headers = CIMultiDict(headers)
        cl = self.headers.get("Content-Length")
        self.content_length = int(cl) if cl is not None else None
        self.content = _FakeStreamContent(chunks, fail_after=fail_after)
        self.reason = reason

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    def close(self):
        return None

    def raise_for_status(self):
        if self.status >= 400:
            raise aiohttp.ClientResponseError(
                request_info=SimpleNamespace(real_url=URL("https://cdn.example.test/v.mp4?token=LEAKED")),
                history=(),
                status=self.status,
                message=self.reason or "Forbidden",
                headers=self.headers,
            )


class _FakeSession:
    def __init__(self, responses):
        self._responses = list(responses)

    def get(self, url, **kwargs):
        return self._responses.pop(0)


def _make_direct_dl(tmp_path: Path, uri: str):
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


@pytest.mark.asyncio
@pytest.mark.parametrize("ctype", ["application/json", "text/plain; charset=utf-8", "application/problem+json"])
async def test_direct_http_rejects_json_and_text_mime_mismatches(tmp_path, monkeypatch, ctype):
    async def _allow(url, **kw):
        return url

    monkeypatch.setattr("bot.web.intake.resolve_and_validate_public_http_url", _allow)
    monkeypatch.setattr(
        "bot.utils.http_pool.get_http_session",
        lambda: _async_val(_FakeSession([_FakeResp(200, {"Content-Type": ctype, "Content-Length": "16"}, [b'{"error":"bad"}'])])),
    )
    dl = _make_direct_dl(tmp_path, "https://cdn.example.test/file.mp4")
    with pytest.raises(RuntimeError, match="JSON/text error payload"):
        await dl._fetch_http(dl.uri, "file.mp4", None)


@pytest.mark.asyncio
async def test_direct_http_resume_preserves_429_retry_after_and_sanitizes_urls(tmp_path, monkeypatch):
    host_telemetry.clear_host_telemetry()

    async def _allow(url, **kw):
        return url

    head_chunk = b"\x00\x00\x00\x18ftypisom" + b"\x00" * 1024
    responses = [
        _FakeResp(
            200,
            {
                "Content-Type": "video/mp4",
                "Content-Length": "4096",
                "Accept-Ranges": "bytes",
                "ETag": '"abc"',
            },
            chunks=[head_chunk, b"second"],
            fail_after=1,
        ),
        _FakeResp(429, {"Retry-After": "42"}, reason="Too Many Requests"),
    ]
    monkeypatch.setattr("bot.web.intake.resolve_and_validate_public_http_url", _allow)
    monkeypatch.setattr("bot.utils.http_pool.get_http_session", lambda: _async_val(_FakeSession(responses)))
    dl = _make_direct_dl(tmp_path, "https://cdn.example.test/video.mp4?token=SECRET")
    try:
        with pytest.raises(download_direct._DirectStatusError) as exc_info:
            await dl._fetch_http(dl.uri, "video.mp4", None)
        assert exc_info.value.status == 429
        assert exc_info.value.http_status == 429
        assert exc_info.value.headers == {"Retry-After": "42"}
        assert "SECRET" not in str(exc_info.value)

        snap = host_telemetry.get_host_health_snapshot()
        assert snap["http_status_counts"]["429"] == 1
        assert snap["extractor_counts"]["direct"] == 1
    finally:
        host_telemetry.clear_host_telemetry()


@pytest.mark.asyncio
async def test_direct_http_sanitizes_client_response_error_query_string(tmp_path, monkeypatch):
    async def _allow(url, **kw):
        return url

    responses = [_FakeResp(403, {"Retry-After": "5"}, reason="Denied")]
    monkeypatch.setattr("bot.web.intake.resolve_and_validate_public_http_url", _allow)
    monkeypatch.setattr("bot.utils.http_pool.get_http_session", lambda: _async_val(_FakeSession(responses)))
    dl = _make_direct_dl(tmp_path, "https://cdn.example.test/video.mp4?token=LEAKED")
    with pytest.raises(download_direct._DirectStatusError) as exc_info:
        await dl._fetch_http(dl.uri, "video.mp4", None)
    assert exc_info.value.status == 403
    assert exc_info.value.headers == {"Retry-After": "5"}
    assert "LEAKED" not in str(exc_info.value)


async def _async_val(val):
    return val


@pytest.mark.asyncio
async def test_download_ytdlp_records_cooldown_defer_and_structured_error_meta(monkeypatch):
    from bot.utils.host_circuit_breaker import HostCoolingDownError

    host_telemetry.clear_host_telemetry()
    try:
        dl = object.__new__(download_ytdlp.YtDlp)
        dl.uri = "https://cdn.example.test/clip.mp4?token=NOLEAK"
        dl.dl_folder = "downloads"
        dl.yt_height = 720
        dl.file_name = "clip.mp4"
        dl.queue_id = None
        dl.auth_required_meta = None
        dl.is_cancelled = False
        dl.download_error = None
        dl.dashboard_progress = SimpleNamespace(display_name="clip.mp4")
        dl.resolved_meta = {}
        dl.aria2 = None

        async def _noop(*a, **kw):
            return None

        dl.log_download = _noop
        dl.clean_download = _noop
        dl.un_register = lambda **kw: None
        monkeypatch.setattr(dl_facade, "logger", _noop)
        monkeypatch.setattr(
            "bot.utils.host_circuit_breaker.with_mirrors",
            lambda *a, **kw: _raise_async(HostCoolingDownError("cdn.example.test", 12.0)),
        )
        assert await dl.start2("clip.mp4", None, None, None) is None
        assert dl.host_cooldown_deferred is True
        snap = host_telemetry.get_host_health_snapshot()
        row = next(h for h in snap["hosts"] if h["host"] == "cdn.example.test")
        assert row["attempts"] == 0
        assert row["deferred_count"] == 1

        err = RuntimeError("failed url=https://cdn.example.test/clip.mp4?token=NOLEAK")
        err.error_category = "rate_limited"
        err.http_status = 429
        err.extractor = "ExampleIE"
        err.ytdlp_version = "2026.12.12"
        monkeypatch.setattr(
            "bot.utils.host_circuit_breaker.with_mirrors",
            lambda *a, **kw: _raise_async(err),
        )
        assert await dl.start2("clip.mp4", None, None, None) is None
        assert dl.download_error_meta == {
            "error_category": "rate_limited",
            "http_status": 429,
            "extractor": "exampleie",
            "ytdlp_version": "2026.12.12",
        }
        assert "NOLEAK" not in dl.download_error
    finally:
        host_telemetry.clear_host_telemetry()


async def _raise_async(exc):
    raise exc


def test_record_failed_job_persists_structured_metadata_and_rejects_url_extractor(tmp_path, monkeypatch):
    from bot.workers.auto import transcode as facade

    monkeypatch.setattr(facade._bot, "failed_jobs", [])
    monkeypatch.setattr(facade._bot, "queue_meta", {})
    monkeypatch.setattr(facade, "save_failed_jobs", lambda *a, **kw: None, raising=False)
    from bot.utils import quarantine_utils

    monkeypatch.setattr(quarantine_utils, "record", lambda item: False)
    job_val = ["clip.mp4", (1, None), ("v", "f", ("yt-dlp", "None"), None, (True, "https://cdn.example.test/v?t=1"))]
    rec = tr._record_failed_job(
        "q-meta-1",
        "clip.mp4",
        "HTTP Error 429",
        job_val=job_val,
        err_type="DOWNLOAD",
        error_category="rate_limited",
        http_status=429,
        extractor="ExampleIE",
        ytdlp_version="2026.12.12",
    )
    assert rec["error_category"] == "rate_limited"
    assert rec["http_status"] == 429
    assert rec["extractor"] == "exampleie"
    assert rec["ytdlp_version"] == "2026.12.12"

    rec2 = tr._record_failed_job(
        "q-meta-2",
        "clip2.mp4",
        "Some failure",
        job_val=job_val,
        err_type="DOWNLOAD",
        extractor="https://evil.example/?tok=1",
    )
    assert "extractor" not in rec2


@pytest.mark.asyncio
async def test_intake_forwards_http_status_into_classify_media_error(monkeypatch):
    from bot.utils import media_registry

    seen_statuses: list[int | None] = []
    real_classify = media_registry.classify_media_error

    def _spy(msg="", detail="", code="", *, http_status=None):
        seen_statuses.append(http_status)
        return real_classify(msg, detail, code, http_status=http_status)

    err = RuntimeError("denied")
    err.http_status = 401

    async def _fail_extract(*a, **kw):
        raise err

    monkeypatch.setattr(media_registry, "classify_media_error", _spy)
    monkeypatch.setattr(ytdlp_utils, "extract_collection", _fail_extract)
    monkeypatch.setattr(intake_uploads.facade, "resolve_and_validate_public_http_url", lambda url, **kw: _async_val(url))
    monkeypatch.setattr(intake_uploads.facade, "_parse_optional_collection_args", lambda data: (None, None, None, "as-listed"))
    with pytest.raises(intake_uploads.facade.APIError):
        await intake_uploads.probe_url({"url": "https://example.test/playlist", "yt": True})
    assert seen_statuses == [401]
