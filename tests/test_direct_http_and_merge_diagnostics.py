"""Regression tests for direct HTTP fail-fast/disk/redirect-loop/diagnostics and ytdlp_utils merge/verify diagnostics."""

from __future__ import annotations

import errno
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.config import conf
from bot.utils import host_telemetry, http_pool, transfer_watchdog, ytdlp_utils
from bot.web import intake
from bot.workers.downloaders import download  # noqa: F401
from bot.workers.downloaders.download_direct import DirectHTTP


def _setup_direct(monkeypatch, tmp_path):
    monkeypatch.setattr(conf, "DISK_MIN_FREE_GB", 0)
    monkeypatch.setattr(
        intake,
        "resolve_and_validate_public_http_url",
        AsyncMock(side_effect=lambda u, **kw: u),
    )
    monkeypatch.setattr(ytdlp_utils, "effective_range_connections", lambda *a, **kw: 2)
    monkeypatch.setattr(transfer_watchdog, "transfer_limit", lambda _n: 2)
    monkeypatch.setattr(transfer_watchdog, "advance", lambda _n: None)
    return download.Downloader(sender=1, uri="https://example.invalid/v.mp4", folder=str(tmp_path))


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 403, 404, 410])
async def test_direct_ranged_terminal_status_fails_fast_without_fallback_get(tmp_path, monkeypatch, status):
    dl = _setup_direct(monkeypatch, tmp_path)
    full_calls = 0

    class FakeResp:
        def __init__(self, st, headers, length):
            self.status = st
            self.reason = f"HTTP {st}"
            self.headers = headers
            self.content_length = length
            self.content = self

        def raise_for_status(self):
            return None

        def close(self):
            return None

    @asynccontextmanager
    async def fake_get(_url, headers, **_kwargs):
        nonlocal full_calls
        if "Range" in headers:
            yield FakeResp(status, {}, 0)
        else:
            full_calls += 1
            yield FakeResp(200, {"Content-Type": "video/mp4", "Accept-Ranges": "bytes"}, 10 << 20)

    events = []
    monkeypatch.setattr(host_telemetry, "record_download_event", lambda *a, **kw: events.append(kw))
    monkeypatch.setattr(http_pool, "get_http_session", AsyncMock(return_value=SimpleNamespace(get=fake_get)))

    with pytest.raises(RuntimeError, match=str(status)) as exc_info:
        await DirectHTTP._fetch_http(dl, "https://example.invalid/v.mp4", "v.mp4", None)
    assert full_calls == 1
    assert getattr(exc_info.value, "http_status", None) == status
    assert getattr(exc_info.value, "stage", "") == "download"
    assert getattr(exc_info.value, "error_category", "") != ""
    assert events and events[-1].get("evidence_code")


@pytest.mark.asyncio
async def test_direct_fallback_checks_disk_space(tmp_path, monkeypatch):
    dl = _setup_direct(monkeypatch, tmp_path)
    monkeypatch.setattr("shutil.disk_usage", lambda _p: SimpleNamespace(free=20 << 20))
    call_n = [0]

    class FakeResp:
        def __init__(self, st, headers, length):
            self.status = st
            self.headers = headers
            self.content_length = length
            self.content = self

        def raise_for_status(self):
            return None

        def close(self):
            return None

        async def iter_chunked(self, _n):
            yield b"x" * 1024

    @asynccontextmanager
    async def fake_get(_url, headers, **_kwargs):
        call_n[0] += 1
        if "Range" in headers:
            yield FakeResp(416, {}, 0)
        elif call_n[0] == 1:
            yield FakeResp(200, {"Content-Type": "video/mp4", "Accept-Ranges": "bytes"}, 10 << 20)
        else:
            yield FakeResp(200, {"Content-Type": "video/mp4"}, 50 << 20)

    monkeypatch.setattr(http_pool, "get_http_session", AsyncMock(return_value=SimpleNamespace(get=fake_get)))
    with pytest.raises(RuntimeError, match="Insufficient disk space"):
        await DirectHTTP._fetch_http(dl, "https://example.invalid/v.mp4", "v.mp4", None)


@pytest.mark.asyncio
async def test_direct_ranged_enospc_fails_fast(tmp_path, monkeypatch):
    dl = _setup_direct(monkeypatch, tmp_path)
    write_attempts = [0]

    def _fail_pwrite(*_a, **_kw):
        write_attempts[0] += 1
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr("os.pwrite", _fail_pwrite)

    class FakeResp:
        def __init__(self, st, headers, length, data=b""):
            self.status = st
            self.headers = headers
            self.content_length = length
            self.content = self
            self._data = data

        def raise_for_status(self):
            return None

        def close(self):
            return None

        async def iter_chunked(self, _n):
            if self._data:
                yield self._data

    @asynccontextmanager
    async def fake_get(_url, headers, **_kwargs):
        if "Range" in headers:
            rng = headers["Range"].removeprefix("bytes=")
            s, e = map(int, rng.split("-"))
            yield FakeResp(
                206,
                {"Content-Range": f"bytes {s}-{e}/{8 << 20}", "Content-Type": "video/mp4"},
                e - s + 1,
                b"\x00\x00\x00\x18ftypisom" + b"0" * 100,
            )
        else:
            yield FakeResp(200, {"Content-Type": "video/mp4", "Accept-Ranges": "bytes"}, 8 << 20)

    monkeypatch.setattr(http_pool, "get_http_session", AsyncMock(return_value=SimpleNamespace(get=fake_get)))
    with pytest.raises(RuntimeError, match="Insufficient disk space"):
        await DirectHTTP._fetch_http(dl, "https://example.invalid/v.mp4", "v.mp4", None)
    assert write_attempts[0] <= 2


@pytest.mark.asyncio
async def test_direct_redirect_loop_detected_immediately(tmp_path, monkeypatch):
    dl = _setup_direct(monkeypatch, tmp_path)
    hits = [0]

    class FakeResp:
        def __init__(self, loc):
            self.status = 302
            self.headers = {"Location": loc}

        def close(self):
            return None

    @asynccontextmanager
    async def fake_get(url, **_kwargs):
        hits[0] += 1
        target = "https://example.invalid/b" if url.endswith("/a") else "https://example.invalid/a"
        yield FakeResp(target)

    monkeypatch.setattr(http_pool, "get_http_session", AsyncMock(return_value=SimpleNamespace(get=fake_get)))
    with pytest.raises(RuntimeError, match="Redirect loop") as exc_info:
        await DirectHTTP._fetch_http(dl, "https://example.invalid/a", "v.mp4", None)
    assert hits[0] == 2
    assert getattr(exc_info.value, "phase", "") == "redirect_check"


def test_build_merge_argv_maps_video_when_video_meta_blank():
    argv = ytdlp_utils._build_merge_argv(
        [
            (Path("/tmp/v.mp4"), {"vcodec": "", "acodec": ""}),
            (Path("/tmp/a.m4a"), {"vcodec": "none", "acodec": "mp4a.40.2"}),
        ],
        Path("/tmp/out.mp4"),
    )
    assert "0:v:0" in argv
    assert "1:a:0" in argv


@pytest.mark.asyncio
async def test_ytdlp_utils_verify_empty_error_carries_structured_attrs(tmp_path, monkeypatch):
    monkeypatch.setattr(ytdlp_utils, "_guard", AsyncMock(return_value=None))
    monkeypatch.setattr(ytdlp_utils, "resolve_and_validate_public_http_url", AsyncMock(side_effect=lambda u, **_: u))
    monkeypatch.setattr(ytdlp_utils, "_collect_worker_site_paths", lambda _f: [])
    monkeypatch.setattr(host_telemetry, "record_download_event", lambda *a, **kw: None)

    class _FakeProc:
        returncode = 0
        stdin = SimpleNamespace(write=lambda _b: None, drain=AsyncMock(), close=lambda: None)
        stdout = SimpleNamespace()
        stderr = None

        async def wait(self):
            return 0

        def kill(self):
            return None

    async def _fake_exec(*_a, **kw):
        _FakeProc.cwd = str(kw.get("cwd") or tmp_path)
        return _FakeProc()

    async def _fake_auth(proc, *, on_result=None, **_kw):
        (Path(proc.cwd) / "media.mp4").write_bytes(b"")
        on_result({"files": [{"path": "media.mp4"}], "extractor": "html5"})
        return 0

    monkeypatch.setattr(ytdlp_utils.asyncio, "create_subprocess_exec", _fake_exec)
    monkeypatch.setattr(ytdlp_utils, "_authorize", _fake_auth)
    with pytest.raises(RuntimeError) as exc_info:
        await ytdlp_utils.download("https://cdn.example.test/v/1", tmp_path / "out.mp4", "best")
    assert getattr(exc_info.value, "error_category", "") == "empty_body"
    assert getattr(exc_info.value, "evidence_code", "") == "empty_body"
    assert getattr(exc_info.value, "stage", "") == "verify"
    assert getattr(exc_info.value, "phase", "") == "size_check"
    assert getattr(exc_info.value, "extractor", "") == "html5"


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["missing_lm", "weak_missing_lm", "lm_ok", "strong_missing", "unversioned"])
async def test_direct_parallel_ranges_preserve_selected_validator(tmp_path, monkeypatch, case):
    import aiohttp
    from aiohttp import web
    import re

    dl = _setup_direct(monkeypatch, tmp_path)
    total = 8 << 20
    original = b"\x00\x00\x00\x18ftypisom" + b"A" * (total - 12)
    changed = original[:12] + b"B" * (total - 12)
    date = "Mon, 01 Jan 2024 00:00:00 GMT"
    initial = {
        "missing_lm": {"Last-Modified": date},
        "weak_missing_lm": {"ETag": 'W/"a"', "Last-Modified": date},
        "lm_ok": {"Last-Modified": date},
        "strong_missing": {"ETag": '"a"'},
        "unversioned": {},
    }[case]
    versioned = case != "unversioned"
    missing = case in ("missing_lm", "weak_missing_lm", "strong_missing")
    ranges = []
    full_requests = 0

    async def respond(request):
        nonlocal full_requests
        value = request.headers.get("Range")
        if not value:
            full_requests += 1
            return web.Response(body=original, headers={
                "Content-Type": "video/mp4", "Accept-Ranges": "bytes", **initial,
            })
        m = re.fullmatch(r"bytes=(\d+)-(\d+)", value)
        assert m
        s, e = map(int, m.groups())
        ranges.append((s, e, request.headers.get("If-Range")))
        headers = {} if missing else initial
        payload = changed if missing and s > 0 else original
        return web.Response(status=206, body=payload[s:e + 1], headers={
            "Content-Type": "video/mp4", "Content-Range": f"bytes {s}-{e}/{total}", **headers,
        })

    app = web.Application()
    app.router.add_get("/v.mp4", respond)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    url = f"http://127.0.0.1:{port}/v.mp4"
    try:
        async with aiohttp.ClientSession() as session:
            monkeypatch.setattr(http_pool, "get_http_session", AsyncMock(return_value=session))
            result = await DirectHTTP._fetch_http(dl, url, "v.mp4", None)
            assert result.is_complete
        assert ranges
        assert all(bool(row[2]) == versioned for row in ranges)
        output = Path(result.files[0].path)
        assert output.stat().st_size == total
        assert output.read_bytes() == original
        assert full_requests == (2 if missing else 1)
        assert not Path(str(output) + ".part").exists()
    finally:
        await runner.cleanup()
