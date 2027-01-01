"""Regression tests for PR 1: public-download compatibility, extractors, headers, and retry resilience."""

from __future__ import annotations

import asyncio
import email.utils
import io
import json
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.utils import (
    download_utils,
    filehost_extractors as fh,
    host_circuit_breaker as hcb,
    media_registry as mr,
    pornhub_extractor as ph,
    ytdlp_utils,
    ytdlp_worker,
)
from bot.workers.auto import transcode_retry


def test_ytdlp_pinned_internals_and_options_compatibility():
    yt_dlp = pytest.importorskip("yt_dlp")
    from yt_dlp.networking._urllib import RedirectHandler, UrllibRH
    from yt_dlp.postprocessor.ffmpeg import FFmpegMergerPP, FFmpegPostProcessor
    from yt_dlp.utils import FormatSorter

    req_text = Path("requirements.txt").read_text(encoding="utf-8")
    assert f"yt-dlp=={yt_dlp.version.__version__}" in req_text
    for attr in ("_make_sslcontext", "_create_instance", "_get_instance", "_get_cookiejar", "_send"):
        assert hasattr(UrllibRH, attr), f"Missing UrllibRH.{attr}"
    assert hasattr(RedirectHandler, "redirect_request")
    assert hasattr(FFmpegPostProcessor, "_determine_executables")
    assert FFmpegMergerPP is not None

    with yt_dlp.YoutubeDL({"quiet": True, "external_downloader": {"m3u8": "native"}}) as ydl:
        assert ydl.params["external_downloader"] == {"m3u8": "native"}
        sorter = FormatSorter(ydl, ["res", "fps", "vcodec:h264", "hdr:12", "ext:mp4:m4a"])
        avc = {"format_id": "1", "url": "https://x.test/1", "vcodec": "avc1", "acodec": "mp4a.40.2", "ext": "mp4", "height": 720, "fps": 30}
        vp9 = {"format_id": "2", "url": "https://x.test/2", "vcodec": "vp9", "acodec": "opus", "ext": "webm", "height": 720, "fps": 30}
        assert sorter.calculate_preference(avc) > sorter.calculate_preference(vp9)


def test_circuit_breaker_per_item_errors_and_short_retry_after():
    clock = [0.0]
    cb = hcb.HostCircuitBreaker(lambda: clock[0])

    # Per-item access errors must not open the host-wide breaker.
    for msg in (
        "This is a private video",
        "Login required to watch",
        "Please sign in to confirm",
        "DRM protected stream",
        "Members paywall content",
    ):
        assert hcb._failure(RuntimeError(msg)) is None

    # First transient 429 with short Retry-After honors server delay instead of forcing 60s.
    cb.record("short.example", "429", retry_after=5.0)
    assert 4.0 <= cb.cooldown("short.example") <= 5.5

    # Subsequent trip escalates exponentially.
    clock[0] = 6.0
    cb.record("short.example", "429", retry_after=5.0)
    assert cb.cooldown("short.example") >= 115.0

    # Clear trips on clean completion after cooldown without requiring probing flag.
    clock[0] = 500.0
    cb.record("short.example", "")
    assert cb.snapshot() == []


def test_circuit_breaker_eviction_preserves_in_flight_hosts():
    clock = [0.0]
    cb = hcb.HostCircuitBreaker(lambda: clock[0])
    admitted, _ = cb.acquire_slot("busy.example")
    assert admitted is True
    for i in range(270):
        cb.record(f"idle-{i}.example", "5xx")
    assert "busy.example" in cb.hosts
    assert len(cb.hosts) == 256


@pytest.mark.asyncio
async def test_with_mirrors_cancel_does_not_steal_other_probe_and_reads_response_headers(monkeypatch):
    from bot.web import intake

    clock = [0.0]
    cb = hcb.HostCircuitBreaker(lambda: clock[0], max_concurrency=2)
    monkeypatch.setattr(hcb, "mirrors", lambda _u: ())
    monkeypatch.setattr(intake, "resolve_and_validate_public_http_url", AsyncMock(side_effect=lambda u, **_: u))

    # Simulate an existing active probe lease owned by someone else.
    for _ in range(3):
        cb.record("probe.example", "5xx")
    clock[0] = 100.0
    admitted, acquired_probe = cb.acquire_slot("probe.example")
    assert admitted is True and acquired_probe is True

    # Non-probe caller cancelled must not clear row.probing.
    async def never_runs(_u):
        raise asyncio.CancelledError

    with pytest.raises(hcb.HostCoolingDownError):
        await hcb.with_mirrors("https://probe.example/v/1", never_runs, registry=cb)
    assert cb.is_open("probe.example") is True

    # Retry-After nested on exc.response.headers is respected.
    class Nested429(Exception):
        status = 429
        response = SimpleNamespace(headers={"Retry-After": "12"})

    async def fail_429(_u):
        raise Nested429("HTTP 429 Too Many Requests")

    with pytest.raises(Nested429):
        await hcb.with_mirrors("https://nested.example/v/1", fail_429, registry=cb)
    assert 10.0 <= cb.cooldown("nested.example") <= 13.0


def test_scheduler_allows_healthy_mirror_when_primary_host_cools_down(monkeypatch):
    from bot.workers.auto import transcode as facade

    now_val = 1000.0
    monkeypatch.setattr(facade.time, "time", lambda: now_val)
    monkeypatch.setattr(facade, "retry_deadlines", lambda: {"host:bunkr.cr": now_val + 60.0})
    monkeypatch.setattr(facade, "retry_eligible_at", lambda _qid, _d: 0.0)
    monkeypatch.setattr(facade._bot, "queue_meta", {})
    monkeypatch.setattr(
        hcb,
        "mirrors",
        lambda u: ("https://bunkr.sk/v/abc",) if "bunkr.cr" in u else (),
    )
    monkeypatch.setattr(hcb.breaker, "host_reason", lambda _h: "5xx")
    monkeypatch.setattr(hcb.breaker, "snapshot", lambda: [])

    queue = {
        ("u", 1): ["clip.mp4", (1, None), ("v", "f", ("yt-dlp", "None"), None, (True, "https://bunkr.cr/v/abc"))],
    }
    picked = transcode_retry.get_next_processable_job(queue)
    assert picked is not None and picked[0] == ("u", 1)

    # 403 block on primary must NOT bypass cooldown via mirror.
    monkeypatch.setattr(hcb.breaker, "host_reason", lambda _h: "403")
    assert transcode_retry.get_next_processable_job(queue) == (None, None)


def test_pornhub_retry_after_bounds_origin_and_ajax_pagination():
    # HTTP-date, float, lowercase headers
    class FakeErr(Exception):
        def __init__(self, headers):
            super().__init__("429")
            self.response = SimpleNamespace(headers=headers)

    assert ph._http_retry_after(FakeErr({"retry-after": "3.5"})) == 3.5
    future_hdr = email.utils.formatdate(time.time() + 25.0, usegmt=True)
    ra_dt = ph._http_retry_after(FakeErr({"RETRY-AFTER": future_hdr}))
    assert ra_dt is not None and 20.0 <= ra_dt <= 26.0

    # Cross-origin more_data_url is rejected.
    assert ph.PornHubProfileIE._same_origin_ajax_url("www.pornhub.com", "https://evil.test/ajax") is None
    assert ph.PornHubProfileIE._same_origin_ajax_url("www.pornhub.com", "/model/test/videos/upload?ajax=1") is not None

    # Ignore <link rel="next"> inside <script>.
    parsed = ph.parse_pornhub_listing_html(
        '<html><head><script><link rel="next" href="?page=99"></script></head><body></body></html>',
        "www.pornhub.com",
    )
    assert parsed["has_next_page"] is False and parsed["max_page"] == 1

    # Neither public nor premium sources receive fabricated age-verification cookies.
    ie = ph.PornHubProfileIE()
    cookies = []
    ie._set_cookie = lambda *a: cookies.append(a)
    ie._set_age_cookies("www.pornhubpremium.com")
    ie._set_age_cookies("www.pornhub.com")
    assert cookies == []

    # Oversized HTML page is rejected cleanly via _BoundedWebpageReader.
    big_body = io.BytesIO(b"x" * (4 * 1024 * 1024 + 1))
    reader = ph._BoundedWebpageReader(big_body)
    with pytest.raises(ph.ExtractorError, match="4 MiB"):
        reader.read()
    assert big_body.closed

    # AJAX pagination advances through pages 2, 3, and 4 using AJAX endpoint.
    fetched_urls = []
    pages = {
        "https://www.pornhub.com/model/demo/videos/upload?page=1": (
            '<ul id="mostRecentVideosSection">'
            '<li data-video-vkey="aaaa1111"><a href="/view_video.php?viewkey=aaaa1111" title="A"></a></li>'
            '</ul><button id="moreDataBtn" data-url="/model/demo/videos/more?ajax=1"></button>'
        ),
        "https://www.pornhub.com/model/demo/videos/more?ajax=1&page=2": (
            '<ul id="mostRecentVideosSection">'
            '<li data-video-vkey="bbbb2222"><a href="/view_video.php?viewkey=bbbb2222" title="B"></a></li>'
            '</ul><button id="moreDataBtn" data-url="/model/demo/videos/more?ajax=2"></button>'
            '<li class="page_next"><a href="?page=3">Next</a></li>'
        ),
        "https://www.pornhub.com/model/demo/videos/more?ajax=2&page=3": (
            '<ul id="mostRecentVideosSection">'
            '<li data-video-vkey="cccc3333"><a href="/view_video.php?viewkey=cccc3333" title="C"></a></li>'
            '</ul>'
        ),
    }

    def fake_dl(url, *_a, **_kw):
        fetched_urls.append(url)
        return pages[url]

    ie._download_webpage_polite = fake_dl
    entries = []
    ie._collect_tab_entries(
        "https://www.pornhub.com/model/demo/videos/upload",
        host="www.pornhub.com",
        item_id="model/demo",
        fallback_title="demo",
        explicit_page=None,
        fetch_cap=50,
        entries=entries,
        seen_vks=set(),
        allow_fallback_to_base=False,
        base_profile_url="https://www.pornhub.com/model/demo",
    )
    assert [e["id"] for e in entries] == ["aaaa1111", "bbbb2222", "cccc3333"]
    assert all("more?ajax=" in u for u in fetched_urls[1:])


def test_filehost_bounded_reader_gofile_cycle_and_domain_sync():
    # Cumulative limit across multiple reads.
    reader = fh._BoundedResponseReader(io.BytesIO(b"a" * 20), limit=12)
    assert len(reader.read(8)) == 8
    with pytest.raises(fh.ExtractorError, match="limit"):
        reader.read(8)

    # Domain registry drift check.
    assert set(fh.BUNKR_DOMAINS) == set(mr.BUNKR_DOMAINS)
    assert set(fh.BALBUMS_DOMAINS) == set(mr.BALBUMS_DOMAINS)

    # Gofile cycle protection.
    gf = fh.GofileIE()
    cycle_node = {"id": "root", "type": "folder", "children": {"c": {"id": "root", "type": "folder"}}}
    assert gf._collect_videos("root", cycle_node, "ua") == []

    # Bunkr sign URL rejects HTTP downgrade.
    bk = fh.BunkrIE()
    with pytest.raises(fh.ExtractorError, match="HTTPS"):
        bk._resolve_signed_cdn("https://cdn.bunkr.test/file.mp4", "http://sign.bunkr.test/sign", "bunkr.cr", "id", "ua")


def test_ytdlp_headers_token_retry_and_worker_options(monkeypatch):
    monkeypatch.setenv(
        "YTDLP_EXTRA_HEADERS",
        json.dumps(
            {
                "Accept-Language": "en-US",
                "Host": "evil.test",
                "Cookie": "sid=secret",
                "Authorization": "Bearer secret",
                "Proxy-Authorization": "Basic abc",
                "Ytdl-socks-proxy": "socks5://127.0.0.1:9050",
                "Content-Length": "99",
            }
        ),
    )
    _, hdrs = ytdlp_utils._resolve_cookies_and_headers()
    assert hdrs == {"Accept-Language": "en-US"}

    # 410 Gone must not be retried as an expiring token error.
    assert ytdlp_utils._is_retryable_token_error({"code": "failed", "message": "HTTP Error 410: Gone"}) is False
    assert ytdlp_utils._is_retryable_token_error({"code": "failed", "message": "signature expired"}) is True

    # Authorized worker opts disable extractor_retries.
    auth_opts = ytdlp_worker._base_ydl_opts({"url": "https://example.test/v"}, authorized_mode=True)
    assert auth_opts["extractor_retries"] == 0
    assert auth_opts["retries"] == 0

    # PornHub canonicalization supports /video/show and /embed.
    assert ytdlp_worker._canonicalize_pornhub_entry_url("https://fr.pornhub.com/video/show?viewkey=ph123456") == (
        "https://www.pornhub.com/view_video.php?viewkey=ph123456",
        "ph123456",
    )
    assert ytdlp_worker._canonicalize_pornhub_entry_url("https://www.pornhub.com/embed/ph654321") == (
        "https://www.pornhub.com/view_video.php?viewkey=ph654321",
        "ph654321",
    )

    # Cross-origin public header stripping.
    cleaned = ytdlp_worker._strip_public_cross_origin_headers(
        {
            "User-Agent": "ua",
            "Referer": "https://origin.test/",
            "Origin": "https://origin.test",
            "X-Api-Key": "k",
            "X-Auth-Token": "t",
            "X-CSRF-Token": "c",
            "Cookie": "a=b",
        }
    )
    assert cleaned == {"User-Agent": "ua"}


@pytest.mark.asyncio
async def test_startup_downloads_blocks_repo_files(monkeypatch):
    from bot.config import conf

    called = []
    monkeypatch.setattr(conf, "THUMB", None)
    monkeypatch.setattr(
        conf,
        "DL_STUFF",
        "https://example.test/requirements.txt,https://example.test/update.py,https://example.test/Dockerfile,https://example.test/logo.png",
    )
    monkeypatch.setattr(download_utils, "download_atomic", AsyncMock(side_effect=lambda _u, name, **_kw: called.append(name)))
    await download_utils.startup_downloads()
    assert called == ["logo.png"]

@pytest.mark.parametrize("reader_cls", [fh._BoundedResponseReader, ph._BoundedWebpageReader])
def test_bounded_readers_preserve_partial_read_bytes_and_exact_limit(reader_cls):
    raw = io.BytesIO(b"0123456789")
    reader = reader_cls(raw, limit=10)
    assert reader.read(0) == b""
    assert raw.tell() == 0
    assert reader.read(3) == b"012"
    assert reader.read(4) == b"3456"
    assert reader.read(3) == b"789"
    assert reader.read(1) == b""
    raw = io.BytesIO(b"0123456789X")
    reader = reader_cls(raw, limit=10)
    assert reader.read(10) == b"0123456789"
    with pytest.raises((fh.ExtractorError, ph.ExtractorError)):
        reader.read(1)
    assert raw.closed
