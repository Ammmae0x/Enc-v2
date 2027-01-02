"""Deterministic offline tests for Universal Media Engine v2 (zero external network calls)."""

from __future__ import annotations

import asyncio
import hashlib
import http.server
import json
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from bot.config import _bot, conf
from bot.utils import engine_adapters as ea
from bot.utils import filehost_extractors as fe
from bot.utils import media_registry as mr
from bot.utils import ytdlp_utils as yt
from bot.utils import ytdlp_worker as worker
from bot.web import intake
from bot.workers.downloaders.download import Downloader
from bot.workers.handlers import queue, queue_enqueue


def _dummy_ydl(params=None):
    return SimpleNamespace(
        params=params or {},
        cookiejar=None,
        Styles=SimpleNamespace(EMPHASIS=""),
        _format_err=lambda msg, *a, **kw: msg,
        report_warning=lambda *a, **kw: None,
        to_screen=lambda *a, **kw: None,
    )


# ---------------------------------------------------------------------------
# 1. Zero-yt_dlp Registry, Cross-Mirror Dedup & Error Classification
# ---------------------------------------------------------------------------


def test_registry_without_yt_dlp_and_bunkr_sync(monkeypatch):
    monkeypatch.setitem(sys.modules, "yt_dlp", None)
    assert mr.BUNKR_DOMAINS == fe.BUNKR_DOMAINS
    assert yt.looks_like_collection_url("https://pixeldrain.com/l/ABC123") is True
    assert yt.looks_like_collection_url("https://pixeldrain.com/u/ABC123") is False
    assert yt.looks_like_collection_url("https://coomer.st/onlyfans/user/alice") is True
    assert yt.looks_like_collection_url("https://coomer.st/onlyfans/user/alice/post/999") is True
    assert yt.looks_like_collection_url("https://coomer.st/onlyfans/user/alice/post/999?att=0") is False
    assert yt.looks_like_collection_url("https://kemono.cr/patreon/user/12345") is True
    assert yt.looks_like_collection_url("https://kemono.cr/patreon/user/12345/post/678") is True
    assert yt.looks_like_collection_url("https://kemono.cr/patreon/user/12345/post/678?att=1") is False
    assert yt.looks_like_collection_url("https://www.erome.com/a/XYZ123") is True
    assert yt.looks_like_collection_url("https://www.redgifs.com/users/alice") is True
    assert yt.looks_like_collection_url("https://www.xvideos.com/profiles/alice") is True
    assert yt.looks_like_collection_url("https://www.xnxx.com/search-video/test") is True
    assert yt.looks_like_collection_url("https://www.eporner.com/profile/alice/") is True
    assert yt.looks_like_collection_url("https://motherless.com/g/123ABC") is True
    assert yt.looks_like_collection_url("https://imgur.com/a/abc123") is True
    assert yt.looks_like_collection_url("https://safe.moe/a/abc123") is True
    assert yt.looks_like_collection_url("https://files.catbox.moe/clip.mp4") is False
    assert yt.looks_like_collection_url("https://example.com/a/not-album") is False
    assert mr.host_matches("evilgofile.io", mr.GOFILE_DOMAINS) is False
    assert mr.host_matches("store1.gofile.io", mr.GOFILE_DOMAINS) is True


def test_cross_mirror_canonical_dedup():
    groups = [
        [
            "https://www.pornhub.com/view_video.php?viewkey=ph998877",
            "https://ar.pornhub.com/view_video.php?viewkey=ph998877&utm_source=tg",
            "https://de.pornhub.org/embed/ph998877",
            "https://m.pornhub.com/shorties/ph998877",
        ],
        [
            "https://www.xvideos.com/video.abc/title",
            "https://xvideos2.com/video.abc/title?fbclid=1",
            "https://m.xvideos.com/video.abc/title",
            "https://xvideos5.com/video.abc/title",
        ],
        [
            "https://www.xnxx.com/video-xyz/clip",
            "https://xnxx2.com/video-xyz/clip",
            "https://xnxx.tv/video-xyz/clip",
        ],
        [
            "https://xhamster.com/videos/demo-12345",
            "https://xhamster2.com/videos/demo-12345",
            "https://m.xhamster.desi/videos/demo-12345",
        ],
        [
            "https://bunkr.cr/f/slugXYZ",
            "https://bunkr.si/f/slugXYZ",
            "https://bunkrr.su/f/slugXYZ",
        ],
        [
            "https://coomer.st/onlyfans/user/alice/post/42",
            "https://coomer.su/onlyfans/user/alice/post/42",
        ],
        [
            "https://kemono.cr/patreon/user/77/post/99",
            "https://kemono.su/patreon/user/77/post/99",
        ],
        [
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            "https://youtu.be/dQw4w9WgXcQ?si=tracking123",
        ],
        [
            "https://twitter.com/user/status/123456",
            "https://x.com/user/status/123456",
        ],
    ]
    seen_group_keys = []
    for grp in groups:
        keys = {mr.dedup_url_key(u) for u in grp}
        assert len(keys) == 1, f"Expected mirror collapse for {grp}, got {keys}"
        seen_group_keys.append(next(iter(keys)))
    assert len(set(seen_group_keys)) == len(groups)

    assert yt.canonical_item_id({"extractor": "PornHub:Profile", "id": "ph1"}) == "ytdlp:pornhub:ph1"
    assert yt.canonical_item_id({"extractor": "BunkrAlbum", "id": "s1"}) == "ytdlp:bunkr:s1"
    assert yt.canonical_item_id({"extractor": "coomer:post", "id": "p1"}) == "ytdlp:coomer:p1"


def test_host_policies_and_error_classification():
    assert mr.get_host_policy("https://bunkr.cr/f/abc").range_connections == 2
    assert mr.get_host_policy("https://c3wi-b.cdn.cr/storage/x.mp4").range_connections == 2
    assert mr.get_host_policy("https://gofile.io/d/abc").range_connections == 4
    assert mr.get_host_policy("https://pixeldrain.com/u/abc").range_connections == 4
    assert mr.get_host_policy("https://files.catbox.moe/abc.mp4").range_connections == 4
    assert mr.get_host_policy("https://txxx.com/videos/1/x/").referer == "https://txxx.com/"

    from bot.utils import telemetry

    with patch.object(telemetry, "read_container_memory", return_value={"pressure_pct": 10.0, "available_bytes": 700 << 20}):
        assert yt.effective_range_connections(4, url="https://bunkr.si/f/x") == 2
        assert yt.effective_range_connections(4, url="https://pixeldrain.com/u/x") == 4
        assert yt.effective_concurrent_fragments(6, url="https://bunkr.cr/a/x") == 3

    assert mr.classify_media_error("Video not available in your country")["category"] == "geo_blocked"
    assert mr.classify_media_error("Sign in to confirm your age")["category"] == "age_verification_required"
    assert mr.classify_media_error("HTTP Error 404: Not Found")["category"] == "expired_or_404"
    assert mr.classify_media_error("HTTP Error 429: Too Many Requests")["category"] == "rate_limited"
    assert mr.classify_media_error("Insufficient disk headroom")["category"] == "disk_space"
    assert mr.classify_media_error("Just a moment... Cloudflare")["category"] == "js_wall"
    assert mr.classify_media_error("HTML/challenge page")["category"] == "non_video"
    assert mr.classify_media_error("Destination blocked", code="auth")["category"] == "ssrf_blocked"
    assert mr.classify_media_error("Download stalled")["category"] == "timeout"


# ---------------------------------------------------------------------------
# 2. Zero-Friction Auto-Detect Intake (Web & Telegram)
# ---------------------------------------------------------------------------


async def test_detect_url_intake_mode_registry_and_loopback_probe(monkeypatch):
    # Zero-network fast-paths
    assert (await intake.detect_url_intake_mode("magnet:?xt=urn:btih:abc", probe_network=False))["mode"] == "magnet"
    assert (await intake.detect_url_intake_mode("https://www.xvideos.com/video.abc/clip", probe_network=False)) == {
        "mode": "ytdlp", "yt": True, "quality": "best", "reason": "known_host"
    }
    assert (await intake.detect_url_intake_mode("https://pixeldrain.com/l/LIST1", probe_network=False))["mode"] == "collection"
    assert (await intake.detect_url_intake_mode("https://files.catbox.moe/abc.mp4", probe_network=False))["mode"] == "direct"
    assert (await intake.detect_url_intake_mode("https://cdn.example.com/playlist/index.m3u8", probe_network=False))["mode"] == "ytdlp"
    assert (await intake.detect_url_intake_mode("https://cdn.example.com/videos/clip.mp4", probe_network=False))["mode"] == "direct"
    assert (await intake.detect_url_intake_mode("https://cdn.example.com/video.mkv", probe_network=False))["mode"] == "direct"

    # Loopback HTTP probe for extensionless unknown URLs
    class ProbeHandler(http.server.BaseHTTPRequestHandler):
        def do_HEAD(self):
            if self.path == "/html":
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
            elif self.path == "/vid":
                self.send_response(200)
                self.send_header("Content-Type", "video/mp4")
                self.end_headers()
            else:
                self.send_response(405)
                self.end_headers()

        def do_GET(self):
            if self.path == "/mp4magic":
                body = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00" + b"\x00" * 64
                self.send_response(206)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                body = b"<!DOCTYPE html><html><head></head><body>challenge</body></html>"
                self.send_response(206)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        def log_message(self, *args):
            return

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), ProbeHandler)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        from contextlib import asynccontextmanager

        import aiohttp

        from bot.utils import public_http

        @asynccontextmanager
        async def _local_req(method, url, **kwargs):
            conn = aiohttp.TCPConnector(force_close=True)
            async with aiohttp.ClientSession(connector=conn) as sess:
                async with sess.request(method, url, **kwargs) as resp:
                    yield resp

        monkeypatch.setattr(intake, "resolve_and_validate_public_http_url", AsyncMock(side_effect=lambda u, **kw: u))
        monkeypatch.setattr(public_http, "request", _local_req)

        assert (await intake.detect_url_intake_mode(f"http://127.0.0.1:{port}/html"))["yt"] is True
        assert (await intake.detect_url_intake_mode(f"http://127.0.0.1:{port}/vid"))["yt"] is False
        assert (await intake.detect_url_intake_mode(f"http://127.0.0.1:{port}/mp4magic"))["mode"] == "direct"
        assert (await intake.detect_url_intake_mode(f"http://127.0.0.1:{port}/htmlmagic"))["yt"] is True
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=5.0)


async def test_telegram_bare_url_autodetect_and_explicit_override(monkeypatch):
    orig_q = dict(_bot.queue)
    orig_m = dict(_bot.queue_meta)
    orig_sas = getattr(_bot, "sas", True)
    _bot.queue.clear()
    _bot.queue_meta.clear()
    _bot.sas = False  # Known extractor URL should still pass even when sas=False!
    try:
        monkeypatch.setattr(queue, "user_is_allowed", lambda *_: True)
        monkeypatch.setattr(queue, "save2db", AsyncMock(return_value=True))
        monkeypatch.setattr(queue, "get_leech_name", AsyncMock(side_effect=AssertionError("Must not call aria2 get_leech_name")))
        monkeypatch.setattr(yt, "validate", AsyncMock(side_effect=lambda u, q=None: (u, yt.parse_quality(q))))

        ev = SimpleNamespace(chat_id=1, sender_id=2, id=10, reply_to=None, is_reply=False, reply=AsyncMock(), client=None)
        await queue.enleech(ev, "https://www.xvideos.com/video.abc/clip", None)
        assert _bot.queue[(1, 10)][2][2][0] == "yt-dlp"
        assert _bot.queue_meta[(1, 10)]["yt_height"] == "best"

        # Explicit -yt -q 720 still works identically.
        ev2 = SimpleNamespace(chat_id=1, sender_id=2, id=11, reply_to=None, is_reply=False, reply=AsyncMock(), client=None)
        await queue.enleech(ev2, "-yt -q 720 https://www.xvideos.com/video.def/clip2", None)
        assert _bot.queue[(1, 11)][2][2][0] == "yt-dlp"
        assert _bot.queue_meta[(1, 11)]["yt_height"] == 720

        # Direct .mp4 link uses aria2/direct path when sas=True.
        _bot.sas = True
        monkeypatch.setattr(queue, "get_leech_name", AsyncMock(return_value=SimpleNamespace(name="direct.mp4", error=None, size=100)))
        ev3 = SimpleNamespace(chat_id=1, sender_id=2, id=12, reply_to=None, is_reply=False, reply=AsyncMock(), client=None)
        await queue.enleech(ev3, "https://files.catbox.moe/abc123.mp4", None)
        assert _bot.queue[(1, 12)][2][2][0] == "aria2"
    finally:
        _bot.sas = orig_sas
        _bot.queue.clear()
        _bot.queue.update(orig_q)
        _bot.queue_meta.clear()
        _bot.queue_meta.update(orig_m)


# ---------------------------------------------------------------------------
# 3. Tier 5 Engine Adapters (Pixeldrain, Coomer/Kemono, MediaFire, Chibisafe, Sendvid, Turbo, KVS)
# ---------------------------------------------------------------------------


def test_pixeldrain_single_and_list():
    ie = ea.PixeldrainIE()
    ie.set_downloader(_dummy_ydl())
    ie._download_json = lambda url, *a, **kw: {
        "id": "PD1", "name": "demo.mp4", "mime_type": "video/mp4", "size": 42000, "date_upload": "2026-12-01T12:00:00Z"
    }
    info = ie._real_extract("https://pixeldrain.com/u/PD1")
    assert info["url"] == "https://pixeldrain.com/api/file/PD1?download"
    assert info["filesize"] == 42000
    assert info["upload_date"] == "20261201"

    ie._download_json = lambda *a, **kw: {"id": "IMG", "name": "pic.png", "mime_type": "image/png"}
    with pytest.raises(ea.ExtractorError, match="does not contain a video"):
        ie._real_extract("https://pixeldrain.com/u/IMG")

    lie = ea.PixeldrainListIE()
    lie.set_downloader(_dummy_ydl({"playlistend": 10}))
    lie._download_json = lambda *a, **kw: {
        "title": "PD Album",
        "files": [
            {"id": "f1", "name": "cover.jpg", "mime_type": "image/jpeg"},
            {"id": "f2", "name": "ep1.mkv", "mime_type": "video/x-matroska", "date_upload": "2026-11-01T00:00:00Z"},
            {"id": "f3", "name": "ep2.mp4", "mime_type": "video/mp4"},
            {"id": "f2", "name": "ep1.mkv", "mime_type": "video/x-matroska"},
        ],
    }
    pl = lie._real_extract("https://pixeldrain.net/l/LST1")
    assert pl["title"] == "PD Album"
    assert [e["id"] for e in pl["entries"]] == ["f2", "f3"]


def test_coomer_kemono_post_and_paginated_profile():
    seen_headers = []
    pie = ea.CoomerKemonoPostIE()
    pie.set_downloader(_dummy_ydl())

    def _fake_post(url, *a, headers=None, **kw):
        seen_headers.append(headers)
        assert "coomer.st/api/v1/" in url
        return {
            "post": {
                "id": "p1",
                "title": "Post One",
                "published": "2026-10-05T08:00:00",
                "file": {"name": "cover.jpg", "path": "/ab/cd/cover.jpg"},
                "attachments": [
                    {"name": "clip1.mp4", "path": "/11/22/clip1.mp4"},
                    {"name": "clip2.webm", "path": "/33/44/clip2.webm"},
                    {"name": "notes.txt", "path": "/55/66/notes.txt"},
                ],
            }
        }

    pie._download_json = _fake_post
    pl = pie._real_extract("https://coomer.su/onlyfans/user/alice/post/p1")
    assert seen_headers[0]["Accept"] == "text/css"
    assert [e["url"] for e in pl["entries"]] == [
        "https://coomer.st/data/11/22/clip1.mp4",
        "https://coomer.st/data/33/44/clip2.webm",
    ]

    # Single attachment ?att=1
    single = pie._real_extract("https://coomer.su/onlyfans/user/alice/post/p1?att=1")
    assert single["ext"] == "webm"
    assert single["url"] == "https://coomer.st/data/33/44/clip2.webm"

    # Paginated profile skips image-only pages and deduplicates across pages
    page0 = [{"id": f"img{i}", "file": {"name": "a.jpg", "path": f"/i/{i}.jpg"}} for i in range(50)]
    page0[49] = {"id": "vidA", "title": "Vid A", "file": {"name": "a.mp4", "path": "/v/a.mp4"}}
    page1 = [
        {"id": "vidA", "title": "Vid A dup", "file": {"name": "a.mp4", "path": "/v/a.mp4"}},
        {"id": "vidB", "title": "Vid B", "file": {"name": "b.mkv", "path": "/v/b.mkv"}},
    ]
    prof = ea.CoomerKemonoProfileIE()
    prof.set_downloader(_dummy_ydl({"playlistend": 100}))
    urls_hit = []

    def _fake_profile(url, *a, **kw):
        urls_hit.append(url)
        return page1 if "?o=50" in url else page0

    prof._download_json = _fake_profile
    res = prof._real_extract("https://kemono.su/patreon/user/4242")
    assert len(urls_hit) == 2
    assert urls_hit[0].startswith("https://kemono.cr/api/v1/patreon/user/4242/posts")
    assert [e["id"] for e in res["entries"]] == ["patreon:4242:vidA", "patreon:4242:vidB"]


def test_mediafire_chibisafe_sendvid_turbo_and_kvs_adapters():
    # MediaFire direct + Cloudflare JS wall
    mf = ea.MediaFireIE()
    mf.set_downloader(_dummy_ydl())
    mf._download_webpage = lambda *a, **kw: (
        '<div class="dl-btn-label" title="clip.mp4">clip.mp4</div>'
        '<a id="downloadButton" href="https://download1234.mediafire.com/xyz/clip.mp4">Download</a>'
    )
    assert mf._real_extract("https://www.mediafire.com/file/abc123/clip.mp4/file")["url"] == "https://download1234.mediafire.com/xyz/clip.mp4"
    mf._download_webpage = lambda *a, **kw: "<html><title>Just a moment...</title></html>"
    with pytest.raises(ea.ExtractorError, match="Cloudflare/JS challenge"):
        mf._real_extract("https://www.mediafire.com/file/abc123/clip.mp4/file")

    # Chibisafe JSON API + HTML fallback
    cb = ea.ChibisafeAlbumIE()
    cb.set_downloader(_dummy_ydl())
    cb._download_json = lambda *a, **kw: {
        "album": {
            "name": "Safe Alb",
            "files": [
                {"uuid": "1", "original": "pic.jpg", "url": "/pic.jpg"},
                {"uuid": "2", "original": "vid.mp4", "url": "/vid.mp4", "type": "video/mp4"},
            ],
        }
    }
    res_cb = cb._real_extract("https://safe.moe/a/ALB99")
    assert res_cb["title"] == "Safe Alb"
    assert [e["url"] for e in res_cb["entries"]] == ["https://safe.moe/vid.mp4"]

    # Sendvid & Turbo
    sv = ea.SendvidIE()
    sv.set_downloader(_dummy_ydl())
    sv._download_webpage = lambda *a, **kw: '<title>SV Clip</title><script>var video_source = "https://videos.sendvid.com/abc.mp4";</script>'
    assert sv._real_extract("https://sendvid.com/abc")["formats"][0]["url"] == "https://videos.sendvid.com/abc.mp4"

    tb = ea.TurboCrIE()
    tb.set_downloader(_dummy_ydl())
    tb._download_webpage = lambda *a, **kw: '<meta property="og:title" content="TB"><video><source src="https://cdn.turbo.cr/v.mp4" type="video/mp4"></video>'
    assert tb._real_extract("https://turbo.cr/v/xyz")["formats"][0]["url"] == "https://cdn.turbo.cr/v.mp4"

    # KVS/HTML5 JSON-LD VideoObject adapter + registration order
    html_ld = (
        '<script type="application/ld+json">'
        '{"@type":"VideoObject","name":"LD Demo","duration":"PT2M5S","contentUrl":"https://cdn.example.com/ld_1080p.mp4"}'
        '</script>'
    )
    parsed = ea.extract_html5_or_kvs_sources(html_ld, "https://porntrex.com/video/1/demo")
    assert parsed["title"] == "LD Demo"
    assert parsed["duration"] == 125.0
    assert parsed["formats"][0]["url"] == "https://cdn.example.com/ld_1080p.mp4"
    assert parsed["formats"][0]["height"] == 1080

    fake_ydl = _dummy_ydl()
    fake_ydl._ies = {"Txxx": SimpleNamespace(ie_key=lambda: "Txxx"), "Generic": SimpleNamespace(ie_key=lambda: "Generic")}
    ea.register_engine_adapters(fake_ydl)
    keys = list(fake_ydl._ies.keys())
    assert keys.index("Pixeldrain") < keys.index("Txxx")
    assert keys.index("Txxx") < keys.index("KvsHtml5Adapter") < keys.index("Generic")


# ---------------------------------------------------------------------------
# 4. Portrait Short-Edge Caps, Stall Watchdog, 429 Step-Down, HTML Reject & Retry
# ---------------------------------------------------------------------------


def test_portrait_short_edge_caps(monkeypatch):
    assert worker._effective_short_edge({"width": 720, "height": 1280}) == 720
    assert worker._effective_short_edge({"width": 1080, "height": 1920}) == 1080
    assert worker._effective_short_edge({"width": 1280, "height": 720}) == 720
    assert worker._effective_short_edge({"height": 720}) == 720
    assert yt.effective_video_short_edge({"width": 720, "height": 1280}) == 720
    assert yt.effective_video_short_edge({"width": 1080, "height": 1920}) == 1080

    monkeypatch.setattr(worker, "authorize", lambda u: None)

    class StubRedirect:
        def redirect_request(self, *a):
            return a[-1]

    class StubBase:
        def __init__(self, opts):
            self.opts = opts

        def process_info(self, info):
            return info

    Guarded720 = worker._make_guarded_cls(StubRedirect, object, StubBase, height_cap=720, mode="download")
    dl = Guarded720({})
    # Portrait 720x1280 PASSES 720 cap
    assert dl.process_info({"id": "p720", "width": 720, "height": 1280, "url": "https://cdn.test/v.mp4"})
    # Portrait 1080x1920 BLOCKED by 720 cap
    with pytest.raises(ValueError, match="limits"):
        dl.process_info({"id": "p1080", "width": 1080, "height": 1920, "url": "https://cdn.test/v.mp4"})
    # Portrait 1080x1920 PASSES 1080 cap
    Guarded1080 = worker._make_guarded_cls(StubRedirect, object, StubBase, height_cap=1080, mode="download")
    assert Guarded1080({}).process_info({"id": "p1080", "width": 1080, "height": 1920, "url": "https://cdn.test/v.mp4"})


async def test_download_stall_watchdog_token_retry_and_html_rejection(tmp_path, monkeypatch):
    monkeypatch.setattr(yt, "validate", AsyncMock(side_effect=lambda u, h=None: (u, h or "best")))
    monkeypatch.setattr(yt, "_guard", AsyncMock())
    monkeypatch.setattr(yt, "inspect_local_media", AsyncMock(return_value={"width": 720, "height": 1280}))

    # 1. Expired-token 403 retries once and succeeds with portrait 720x1280 under cap=720.
    calls = {"n": 0}

    async def spawn_retry(*args, cwd, **kwargs):
        calls["n"] += 1
        stream = asyncio.StreamReader()
        if calls["n"] == 1:
            stream.feed_data((json.dumps({"type": "error", "code": "failed", "message": "HTTP 403", "detail": "HTTP Error 403: Signature expired"}) + "\n").encode())
            stream.feed_eof()
            return SimpleNamespace(returncode=1, stdin=Mock(write=Mock(), drain=AsyncMock(), close=Mock()), stdout=stream, wait=AsyncMock(return_value=1), kill=Mock())
        (Path(cwd) / "media.mp4").write_bytes(b"\x00\x00\x00\x18ftypisom" + b"\x00" * 64)
        stream.feed_data((json.dumps({"type": "result", "files": [{"path": "media.mp4"}], "download_mode": "ranged-4"}) + "\n").encode())
        stream.feed_eof()
        return SimpleNamespace(returncode=0, stdin=Mock(write=Mock(), drain=AsyncMock(), close=Mock()), stdout=stream, wait=AsyncMock(return_value=0), kill=Mock())

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn_retry)
    out = await yt.download("https://93.184.216.34/v.mp4", tmp_path / "ok.mkv", 720)
    assert Path(out).is_file() and calls["n"] == 2

    # 2. Fake 200 OK HTML payload rejected cleanly.
    async def spawn_html(*args, cwd, **kwargs):
        (Path(cwd) / "media.mp4").write_bytes(b"<!DOCTYPE html><html><body>Access denied</body></html>")
        stream = asyncio.StreamReader()
        stream.feed_data((json.dumps({"type": "result", "files": [{"path": "media.mp4"}]}) + "\n").encode())
        stream.feed_eof()
        return SimpleNamespace(returncode=0, stdin=Mock(write=Mock(), drain=AsyncMock(), close=Mock()), stdout=stream, wait=AsyncMock(return_value=0), kill=Mock())

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn_html)
    with pytest.raises(RuntimeError, match="HTML/challenge page"):
        await yt.download("https://93.184.216.34/fake.mp4", tmp_path / "fake.mkv", "best")

    # 3. Stall watchdog aborts hung worker and retries once.
    stall_calls = {"n": 0}

    async def spawn_stall(*args, cwd, **kwargs):
        stall_calls["n"] += 1
        stream = asyncio.StreamReader()
        stream.feed_data((json.dumps({"type": "progress", "downloaded_bytes": 1024, "total_bytes": 4096}) + "\n").encode())
        # Never feeds EOF -> hangs!
        return SimpleNamespace(returncode=None, stdin=Mock(write=Mock(), drain=AsyncMock(), close=Mock()), stdout=stream, wait=AsyncMock(return_value=-9), kill=Mock())

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn_stall)
    with pytest.raises(RuntimeError, match="stalled"):
        await yt.download("https://93.184.216.34/hang.mp4", tmp_path / "hang.mkv", "best", stall_timeout=0.08)
    assert stall_calls["n"] == 2


def test_ranged_429_step_down_and_mpegts_aac_bsf(tmp_path, monkeypatch):
    yt_dlp = pytest.importorskip("yt_dlp")
    from yt_dlp.networking._urllib import RedirectHandler, UrllibRH

    # MPEG-TS AAC gets aac_adtstoasc even when protocol is not m3u8.
    argv = yt._build_merge_argv(
        [
            (tmp_path / "v.ts", {"vcodec": "h264", "acodec": "none", "ext": "ts"}),
            (tmp_path / "a.ts", {"vcodec": "none", "acodec": "aac", "ext": "ts"}),
        ],
        tmp_path / "out.mkv",
    )
    assert "-bsf:a:0" in argv and "aac_adtstoasc" in argv

    # 429 step-down: 4 connections hit 429, step down to 2 connections and SUCCEED with byte integrity.
    payload = b"ABCD1234" * 131072  # 1 MiB
    expected_sha = hashlib.sha256(payload).hexdigest()
    attempts = []

    class StepDownHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            rng = self.headers.get("Range")
            if self.path == "/html":
                self.send_response(206)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Range", f"bytes 0-0/{len(payload)}")
                self.send_header("Content-Length", "1")
                self.end_headers()
                self.wfile.write(b"<")
                return
            if rng == "bytes=0-0":
                self.send_response(206)
                self.send_header("Content-Range", f"bytes 0-0/{len(payload)}")
                self.send_header("Content-Length", "1")
                self.end_headers()
                self.wfile.write(payload[:1])
                return
            if rng and rng.startswith("bytes="):
                s_str, e_str = rng[6:].split("-", 1)
                start, end = int(s_str), int(e_str)
                # Reject 4-way slice size (262144), accept 2-way slice size (524288)!
                span = end - start + 1
                attempts.append(span)
                if span < 500000:
                    self.send_response(429)
                    self.send_header("Retry-After", "0")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                body = payload[start : end + 1]
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{end}/{len(payload)}")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        def log_message(self, *args):
            return

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), StepDownHandler)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    monkeypatch.setattr(worker, "authorize", lambda u: None)
    try:
        GuardedDL = worker._make_guarded_cls(RedirectHandler, UrllibRH, yt_dlp.YoutubeDL, height_cap=None, mode="download")
        with GuardedDL(worker._base_ydl_opts({})) as ydl:
            ydl._range_connections = 4
            ydl._range_threshold_bytes = 512 * 1024
            out_file = tmp_path / "stepdown.mp4"
            with patch.object(worker, "_RANGE_CHUNK_SIZE", 131072):
                res = ydl.dl(str(out_file), {"url": f"http://127.0.0.1:{port}/file.mp4", "ext": "mp4", "protocol": "http"})
            assert res == (True, True)
            assert ydl._download_mode == "ranged-2"
            assert hashlib.sha256(out_file.read_bytes()).hexdigest() == expected_sha

            with pytest.raises(ValueError, match="HTML/challenge page"):
                worker._download_ranged_http(
                    ydl,
                    str(tmp_path / "bad.mp4"),
                    {"url": f"http://127.0.0.1:{port}/html", "ext": "mp4"},
                    range_connections=4,
                    threshold_bytes=512 * 1024,
                    buffer_size=65536,
                    reserve=0,
                )
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=5.0)


async def test_direct_http_rejects_html_200_response(tmp_path, monkeypatch):
    from contextlib import asynccontextmanager

    from bot.utils import http_pool

    monkeypatch.chdir(tmp_path)
    (tmp_path / "downloads").mkdir()
    monkeypatch.setattr(conf, "DISK_MIN_FREE_GB", 0)
    monkeypatch.setattr(intake, "resolve_and_validate_public_http_url", AsyncMock(side_effect=lambda u, **kw: u))

    class FakeResp:
        status = 200
        headers = {"Content-Type": "text/html; charset=utf-8"}
        content_length = 64

        def raise_for_status(self):
            return None

    @asynccontextmanager
    async def _ctx(*a, **kw):
        yield FakeResp()

    monkeypatch.setattr(http_pool, "get_http_session", AsyncMock(return_value=SimpleNamespace(get=_ctx)))
    dl = Downloader(sender=1, uri="https://93.184.216.34/fake.mp4", folder="downloads/")
    with pytest.raises(RuntimeError, match="HTML/challenge page"):
        await dl._download_http_direct("fake.mp4", None)
    assert not list((tmp_path / "downloads").iterdir())


def test_queue_js_removed_download_method_dropdown():
    src = Path("bot/web/js/views/queue.js").read_text("utf-8")
    assert "Download method" not in src
    assert "q-extractor" not in src
    assert "Item limit (albums/profiles)" in src
    assert "parseLimit" in src


def test_extract_collection_flags_accepts_all_and_bounds():
    _, lim_all, *_, err = queue_enqueue._extract_yt_collection_flags("--limit all https://pixeldrain.com/l/ABC")
    assert err is None and lim_all == yt.MAX_PLAYLIST_ITEMS_LIMIT
    _, lim_num, *_, err2 = queue_enqueue._extract_yt_collection_flags("-limit 500 https://pixeldrain.com/l/ABC")
    assert err2 is None and lim_num == 500


# ---------------------------------------------------------------------------
# 5. PR #556 Codex P2 Review Regression Tests
# ---------------------------------------------------------------------------


def test_mpd_manifest_expanded_via_extract_mpd_formats():
    mpd_calls = []
    parsed_reps = [
        {"format_id": "dash-v720", "url": "https://cdn.example.com/seg_720.m4s", "height": 720, "vcodec": "avc1", "acodec": "none"},
        {"format_id": "dash-a128", "url": "https://cdn.example.com/seg_audio.m4s", "vcodec": "none", "acodec": "mp4a.40.2"},
    ]

    def _fake_mpd(mpd_url, video_id, mpd_id=None, fatal=True, headers=None, **kw):
        mpd_calls.append((mpd_url, video_id, mpd_id, fatal, dict(headers or {})))
        return [dict(r) for r in parsed_reps]

    ie = ea.KvsHtml5AdapterIE()
    ie.set_downloader(_dummy_ydl())
    ie._download_webpage = lambda *a, **kw: (
        '<title>DASH Clip</title>'
        '<video><source src="https://cdn.example.com/stream/manifest.mpd" type="application/dash+xml"></video>'
    )
    ie._extract_mpd_formats = _fake_mpd

    info = ie._real_extract("https://porntrex.com/video/42/dash-clip")
    assert len(mpd_calls) == 1
    assert mpd_calls[0][0] == "https://cdn.example.com/stream/manifest.mpd"
    assert mpd_calls[0][3] is False
    assert mpd_calls[0][4]["Referer"] == "https://porntrex.com/"
    assert [f["format_id"] for f in info["formats"]] == ["dash-v720", "dash-a128"]
    assert all(f["http_headers"]["Referer"] == "https://porntrex.com/" for f in info["formats"])
    assert all(not f["url"].endswith(".mpd") for f in info["formats"])

    # Empty MPD expansion drops bare manifest URL cleanly rather than returning it raw.
    ie._extract_mpd_formats = lambda *a, **kw: []
    with pytest.raises(ea.ExtractorError, match="No playable public video"):
        ie._real_extract("https://porntrex.com/video/42/dash-clip")


def test_coomer_kemono_post_collection_routing():
    assert mr.looks_like_collection_url("https://coomer.st/onlyfans/user/alice/post/12345") is True
    assert mr.looks_like_collection_url("https://kemono.cr/patreon/user/99/post/12345") is True
    assert mr.looks_like_collection_url("https://coomer.su/fansly/user/bob/post/12345?att=") is True
    assert mr.looks_like_collection_url("https://coomer.st/onlyfans/user/alice/post/12345?att=0") is False
    assert mr.looks_like_collection_url("https://kemono.cr/patreon/user/99/post/12345?att=2") is False
    assert mr.looks_like_collection_url("https://coomer.st/onlyfans/user/alice/post/12345?ATT=1") is False


async def test_direct_http_ranged_mid_transfer_disk_reserve_abort(tmp_path, monkeypatch):
    import os
    import shutil
    from contextlib import asynccontextmanager

    from bot.utils import http_pool

    monkeypatch.chdir(tmp_path)
    (tmp_path / "downloads").mkdir()
    monkeypatch.setattr(conf, "DISK_MIN_FREE_GB", 1)
    monkeypatch.setattr(intake, "resolve_and_validate_public_http_url", AsyncMock(side_effect=lambda u, **kw: u))

    total_size = 8 << 20
    free_values = iter([2 << 30, 512 << 20, 512 << 20, 512 << 20])
    last_free = [512 << 20]

    def _fake_disk_usage(_path):
        try:
            last_free[0] = next(free_values)
        except StopIteration:
            pass
        return SimpleNamespace(free=last_free[0])

    monkeypatch.setattr(shutil, "disk_usage", _fake_disk_usage)

    class FakeResp:
        def __init__(self, status, headers, body_chunks):
            self.status = status
            self.headers = headers
            self.content_length = total_size
            self._chunks = body_chunks
            self.content = self

        def raise_for_status(self):
            return None

        def close(self):
            return None

        async def iter_chunked(self, size):
            for ch in self._chunks:
                yield ch

    @asynccontextmanager
    async def _fake_get(url, headers=None, **kw):
        if headers and "Range" in headers:
            s_str, e_str = headers["Range"][6:].split("-", 1)
            span = int(e_str) - int(s_str) + 1
            chunk_sz = 262_144
            n_chunks = span // chunk_sz
            chunks = [b"\x00\x00\x00\x18ftypisom" + b"A" * (chunk_sz - 12)] + [b"B" * chunk_sz] * (n_chunks - 1)
            yield FakeResp(206, {"Content-Type": "video/mp4", "Content-Range": f"bytes {s_str}-{e_str}/{total_size}"}, chunks)
        else:
            yield FakeResp(200, {"Content-Type": "video/mp4", "Accept-Ranges": "bytes"}, [])

    monkeypatch.setattr(http_pool, "get_http_session", AsyncMock(return_value=SimpleNamespace(get=_fake_get)))
    dl = Downloader(sender=1, uri="https://93.184.216.34/big.mp4", folder="downloads/")
    with pytest.raises(RuntimeError, match="Insufficient disk space during HTTP download"):
        await dl._download_http_direct("big.mp4", None)
    assert not list((tmp_path / "downloads").iterdir())
    assert os.path.exists(tmp_path / "downloads")


async def test_direct_http_ranged_cancels_and_awaits_siblings_before_fd_close(tmp_path, monkeypatch):
    import os
    import shutil
    from contextlib import asynccontextmanager

    from bot.utils import http_pool

    monkeypatch.chdir(tmp_path)
    (tmp_path / "downloads").mkdir()
    monkeypatch.setattr(conf, "DISK_MIN_FREE_GB", 0)
    monkeypatch.setattr(shutil, "disk_usage", lambda _p: SimpleNamespace(free=10 << 30))
    monkeypatch.setattr(intake, "resolve_and_validate_public_http_url", AsyncMock(side_effect=lambda u, **kw: u))

    total_size = 8 << 20
    events: list[str] = []
    closed = {"done": False}
    writes_after_close = {"count": 0}
    worker1_started = asyncio.Event()

    real_close = os.close
    real_pwrite = os.pwrite

    def _tracked_close(fd):
        events.append("fd_close")
        closed["done"] = True
        return real_close(fd)

    def _tracked_pwrite(fd, data, offset):
        if closed["done"]:
            writes_after_close["count"] += 1
        events.append(f"pwrite:{offset}")
        return real_pwrite(fd, data, offset)

    monkeypatch.setattr(os, "close", _tracked_close)
    monkeypatch.setattr(os, "pwrite", _tracked_pwrite)

    class StaggeredResp:
        def __init__(self, status, headers, is_html=False, is_slow=False):
            self.status = status
            self.headers = headers
            self.content_length = total_size
            self._is_html = is_html
            self._is_slow = is_slow
            self.content = self

        def raise_for_status(self):
            return None

        def close(self):
            return None

        async def iter_chunked(self, size):
            if self._is_html:
                await worker1_started.wait()
                events.append("w0_html")
                yield b"<!DOCTYPE html><html><body>blocked</body></html>"
                return
            if self._is_slow:
                worker1_started.set()
                try:
                    await asyncio.sleep(5.0)
                    events.append("w1_late_chunk")
                    yield b"Z" * size
                except asyncio.CancelledError:
                    events.append("w1_cancelled")
                    raise

    @asynccontextmanager
    async def _fake_get(url, headers=None, **kw):
        if headers and "Range" in headers:
            requested = headers["Range"][6:]
            range_headers = {"Content-Type": "video/mp4", "Content-Range": f"bytes {requested}/{total_size}"}
            if headers["Range"].startswith("bytes=0-"):
                yield StaggeredResp(206, range_headers, is_html=True)
            else:
                yield StaggeredResp(206, range_headers, is_slow=True)
        else:
            yield StaggeredResp(200, {"Content-Type": "video/mp4", "Accept-Ranges": "bytes"})

    monkeypatch.setattr(http_pool, "get_http_session", AsyncMock(return_value=SimpleNamespace(get=_fake_get)))
    dl = Downloader(sender=1, uri="https://93.184.216.34/stagger.mp4", folder="downloads/")
    with pytest.raises(RuntimeError, match="HTML/challenge page"):
        await dl._download_http_direct("stagger.mp4", None)

    assert "w0_html" in events
    assert "w1_cancelled" in events
    assert "fd_close" in events
    assert events.index("w1_cancelled") < events.index("fd_close")
    assert "w1_late_chunk" not in events
    assert writes_after_close["count"] == 0
    assert not list((tmp_path / "downloads").iterdir())


def test_coomer_kemono_namespaced_ids_prevent_cross_service_creator_collisions():
    def _post_payload(title, rel_path):
        return {
            "post": {
                "id": "shared99",
                "title": title,
                "file": {"name": "clip.mp4", "path": rel_path},
                "attachments": [],
            }
        }

    def _multi_post_payload(title):
        return {
            "post": {
                "id": "shared99",
                "title": title,
                "file": {},
                "attachments": [
                    {"name": "one.mp4", "path": "/11/22/one.mp4"},
                    {"name": "two.mp4", "path": "/33/44/two.mp4"},
                ],
            }
        }

    pie = ea.CoomerKemonoPostIE()
    pie.set_downloader(_dummy_ydl())
    pie._download_json = lambda url, *a, **kw: _post_payload(
        "Clip",
        f"/{url.split('/api/v1/')[1].split('/post/')[0].replace('/', '_')}/clip.mp4",
    )

    a = pie._real_extract("https://coomer.st/onlyfans/user/alice/post/shared99")
    b = pie._real_extract("https://coomer.st/fansly/user/alice/post/shared99")
    c = pie._real_extract("https://coomer.st/onlyfans/user/bob/post/shared99")
    assert [a["id"], b["id"], c["id"]] == [
        "onlyfans:alice:shared99",
        "fansly:alice:shared99",
        "onlyfans:bob:shared99",
    ]
    cids = [yt.canonical_item_id(x) for x in (a, b, c)]
    assert len(set(cids)) == 3
    fresh, skipped = yt.partition_duplicates([a, b, c], {}, {}, {}, ())
    assert len(fresh) == 3 and len(skipped) == 0

    pie._download_json = lambda *a, **kw: _multi_post_payload("Multi")
    pl = pie._real_extract("https://coomer.st/onlyfans/user/alice/post/shared99")
    assert pl["id"] == "onlyfans:alice:shared99"
    assert [e["id"] for e in pl["entries"]] == [
        "onlyfans:alice:shared99_0",
        "onlyfans:alice:shared99_1",
    ]

    prof = ea.CoomerKemonoProfileIE()
    prof.set_downloader(_dummy_ydl({"playlistend": 10}))
    prof._download_json = lambda *a, **kw: [
        {"id": "shared99", "title": "Shared", "file": {"name": "clip.mp4", "path": "/aa/bb/clip.mp4"}}
    ]
    pa = prof._real_extract("https://coomer.st/onlyfans/user/alice")["entries"][0]
    pb = prof._real_extract("https://coomer.st/fansly/user/alice")["entries"][0]
    pc = prof._real_extract("https://coomer.st/onlyfans/user/bob")["entries"][0]
    assert [pa["id"], pb["id"], pc["id"]] == [a["id"], b["id"], c["id"]]
    fresh_p, skipped_p = yt.partition_duplicates([pa, pb, pc], {}, {}, {}, ())
    assert len(fresh_p) == 3 and len(skipped_p) == 0


# ---------------------------------------------------------------------------
# 6. Benchmark Audit Fixes (UA/retry, pre-byte stall, Sendvid, 403, image, mode)
# ---------------------------------------------------------------------------


async def test_direct_http_browser_ua_disconnect_retry_and_image_rejection(tmp_path, monkeypatch):
    from contextlib import asynccontextmanager

    import aiohttp

    from bot.utils import http_pool

    monkeypatch.chdir(tmp_path)
    (tmp_path / "downloads").mkdir()
    monkeypatch.setattr(conf, "DISK_MIN_FREE_GB", 0)
    monkeypatch.setattr(intake, "resolve_and_validate_public_http_url", AsyncMock(side_effect=lambda u, **kw: u))

    class FakeContent:
        def __init__(self, chunks):
            self._chunks = list(chunks)

        async def iter_chunked(self, size):
            for ch in self._chunks:
                yield ch

    class FakeResp:
        def __init__(self, status=200, headers=None, content_length=0, chunks=()):
            self.status = status
            self.headers = headers or {}
            self.content_length = content_length
            self.content = FakeContent(chunks)

        def raise_for_status(self):
            return None

        def close(self):
            return None

    # 1. Initial GET disconnects once, retries with browser UA, ranged workers get 500 -> fallback GET disconnects once -> retry succeeds.
    seen_calls = []
    mp4_head = b"\x00\x00\x00\x18ftypisom" + b"\x00" * 40
    total_sz = 9 << 20
    non_range_calls = {"n": 0}

    @asynccontextmanager
    async def _get(url, headers=None, **kw):
        hdrs = dict(headers or {})
        seen_calls.append({"url": url, "headers": hdrs})
        if "Range" in hdrs:
            yield FakeResp(500, {"Content-Type": "text/plain"}, 0, ())
            return
        non_range_calls["n"] += 1
        n = non_range_calls["n"]
        if n == 1:
            raise aiohttp.ServerDisconnectedError("dropped initial")
        if n == 2:
            yield FakeResp(200, {"Content-Type": "video/mp4", "Accept-Ranges": "bytes"}, total_sz, ())
            return
        if n == 3:
            raise aiohttp.ServerDisconnectedError("dropped fallback")
        yield FakeResp(200, {"Content-Type": "video/mp4"}, len(mp4_head), (mp4_head,))

    monkeypatch.setattr(http_pool, "get_http_session", AsyncMock(return_value=SimpleNamespace(get=_get)))
    dl = Downloader(sender=1, uri="https://93.184.216.34/catbox.mp4", folder="downloads/")
    res = await dl._download_http_direct("catbox.mp4", None)
    assert res.is_complete is True
    assert non_range_calls["n"] == 4
    for call in seen_calls:
        assert call["headers"].get("User-Agent") == mr.DEFAULT_BROWSER_UA
    assert any("Range" in c["headers"] for c in seen_calls)
    (tmp_path / "downloads" / "catbox.mp4").unlink()

    # 2. Image Content-Type rejected cleanly.
    @asynccontextmanager
    async def _img_ctype(url, headers=None, **kw):
        assert (headers or {}).get("User-Agent") == mr.DEFAULT_BROWSER_UA
        yield FakeResp(200, {"Content-Type": "image/jpeg"}, 64, (b"\xff\xd8\xff\xe0" + b"\x00" * 60,))

    monkeypatch.setattr(http_pool, "get_http_session", AsyncMock(return_value=SimpleNamespace(get=_img_ctype)))
    with pytest.raises(RuntimeError, match="image or non-video payload"):
        await dl._download_http_direct("avatar.mp4", None)
    assert not list((tmp_path / "downloads").iterdir())

    # 3. Video Content-Type with JPEG magic bytes rejected cleanly.
    @asynccontextmanager
    async def _img_magic(url, headers=None, **kw):
        yield FakeResp(200, {"Content-Type": "video/mp4"}, 64, (b"\xff\xd8\xff\xe0" + b"\x00" * 60,))

    monkeypatch.setattr(http_pool, "get_http_session", AsyncMock(return_value=SimpleNamespace(get=_img_magic)))
    with pytest.raises(RuntimeError, match="image or non-video payload"):
        await dl._download_http_direct("avatar2.mp4", None)
    assert not list((tmp_path / "downloads").iterdir())


async def test_pre_first_byte_stall_watchdog_retries_and_aborts(tmp_path, monkeypatch):
    monkeypatch.setattr(yt, "validate", AsyncMock(side_effect=lambda u, h=None: (u, h or "best")))
    monkeypatch.setattr(yt, "_guard", AsyncMock())
    monkeypatch.setattr(yt, "_MIN_FIRST_BYTE_STALL_TIMEOUT_S", 0.08)

    procs = []

    async def spawn_silent_hang(*args, cwd, **kwargs):
        stream = asyncio.StreamReader()  # Never emits progress or EOF
        kill_mock = Mock()
        proc = SimpleNamespace(
            returncode=None,
            stdin=Mock(write=Mock(), drain=AsyncMock(), close=Mock()),
            stdout=stream,
            wait=AsyncMock(return_value=-9),
            kill=kill_mock,
        )
        procs.append(proc)
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn_silent_hang)
    with pytest.raises(RuntimeError, match="Download stalled") as exc_info:
        await yt.download("https://93.184.216.34/hang_no_bytes.mp4", tmp_path / "hang.mkv", "best", stall_timeout=0.08)
    assert len(procs) == 2
    assert all(p.kill.called for p in procs)
    assert mr.classify_media_error(str(exc_info.value))["category"] == "timeout"


def test_sendvid_filters_og_video_wrapper_and_ranks_sources():
    # extract_html5_or_kvs_sources places og:video below <source> and JSON-LD contentUrl at equal height.
    page = (
        '<meta property="og:video" content="https://example.com/wrapper.mp4"/>'
        '<video><source src="https://cdn.example.com/real.mp4" type="video/mp4"></video>'
    )
    parsed = ea.extract_html5_or_kvs_sources(page, "https://example.com/watch")
    assert [f["url"] for f in parsed["formats"]] == [
        "https://example.com/wrapper.mp4",
        "https://cdn.example.com/real.mp4",
    ]

    page_ld = (
        '<script type="application/ld+json">{"@type":"VideoObject","contentUrl":"https://cdn.example.com/ld.mp4"}</script>'
        '<meta property="og:video" content="https://example.com/og.mp4"/>'
    )
    parsed_ld = ea.extract_html5_or_kvs_sources(page_ld, "https://example.com/watch")
    assert parsed_ld["formats"][-1]["url"] == "https://cdn.example.com/ld.mp4"

    # SendvidIE filters out sendvid.com/<id>.mp4 HTML wrapper and prioritizes var video_source + <source>.
    sv = ea.SendvidIE()
    sv.set_downloader(_dummy_ydl())
    sv_html = (
        '<title>SV Real</title>'
        '<meta property="og:video" content="https://sendvid.com/7ujezpbp.mp4"/>'
        '<meta property="og:video:secure_url" content="https://www.sendvid.com/7ujezpbp.mp4?foo=1"/>'
        '<video><source src="https://videos3.sendvid.com/6f/77/7ujezpbp.mp4?tok=1" type="video/mp4"></video>'
        '<script>var video_source = "https://videos3.sendvid.com/6f/77/7ujezpbp.mp4?tok=1";</script>'
    )
    sv._download_webpage = lambda *a, **kw: sv_html
    res = sv._real_extract("https://sendvid.com/7ujezpbp")
    urls = [f["url"] for f in res["formats"]]
    assert urls == ["https://videos3.sendvid.com/6f/77/7ujezpbp.mp4?tok=1"]

    # Unconditional var video_source extraction even when og:video was present in HTML.
    sv._download_webpage = lambda *a, **kw: (
        '<meta property="og:video" content="https://sendvid.com/abc123.mp4"/>'
        '<script>var video_source = "https://videos2.sendvid.com/aa/bb/abc123.mp4";</script>'
    )
    res2 = sv._real_extract("https://sendvid.com/abc123")
    assert res2["formats"][-1]["url"] == "https://videos2.sendvid.com/aa/bb/abc123.mp4"


def test_classify_media_error_forbidden_and_no_formats():
    assert mr.classify_media_error("yt-dlp failed", "ERROR: HTTP Error 403: Forbidden")["category"] == "forbidden"
    assert mr.classify_media_error("Rule34Video: No video formats found!")["category"] == "extractor_no_formats"
    assert mr.classify_media_error("No formats found for URL")["category"] == "extractor_no_formats"
    # More specific categories continue to take precedence over 403.
    assert mr.classify_media_error("HTTP Error 403", "Cloudflare just a moment")["category"] == "js_wall"
    assert mr.classify_media_error("HTTP Error 403", "geo restriction in your country")["category"] == "geo_blocked"
    assert mr.classify_media_error("HTTP Error 403", "Please sign in with cookies")["category"] == "cookie_required"
    assert mr.classify_media_error("HTTP Error 429", "403 quota exceeded")["category"] == "rate_limited"
    assert mr.classify_media_error("HTTP Error 404", "403 not found")["category"] == "expired_or_404"


async def test_looks_like_image_magic_and_inspect_value_error_handling(tmp_path, monkeypatch):
    assert mr.looks_like_image_magic(b"\xff\xd8\xff\xe0\x00\x10JFIF") is True
    assert mr.looks_like_image_magic(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR") is True
    assert mr.looks_like_image_magic(b"GIF87a\x01\x00\x01\x00") is True
    assert mr.looks_like_image_magic(b"GIF89a\x01\x00\x01\x00") is True
    assert mr.looks_like_image_magic(b"RIFF\x24\x00\x00\x00WEBP") is True
    assert mr.looks_like_image_magic(b"BM\x36\x00\x00\x00") is True
    assert mr.looks_like_image_magic(b'  <svg xmlns="http://www.w3.org/2000/svg"></svg>') is True
    assert mr.looks_like_image_magic(b'<?xml version="1.0"?><svg></svg>') is True

    # Non-image video headers must not false-positive.
    assert mr.looks_like_image_magic(b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00") is False
    assert mr.looks_like_image_magic(b"\x1a\x45\xdf\xa3\x9f\x42\x86\x81") is False
    ts_buf = bytearray(400)
    ts_buf[0] = ts_buf[188] = ts_buf[376] = 0x47
    assert mr.looks_like_image_magic(bytes(ts_buf)) is False
    assert mr.looks_like_image_magic(b"RIFF\x24\x00\x00\x00AVI ") is False
    assert mr.looks_like_image_magic(b"") is False

    monkeypatch.setattr(yt, "validate", AsyncMock(side_effect=lambda u, h=None: (u, h or "best")))
    monkeypatch.setattr(yt, "_guard", AsyncMock())
    inspect_mock = AsyncMock(side_effect=ValueError("No readable streams in sampled media"))
    monkeypatch.setattr(yt, "inspect_local_media", inspect_mock)

    # 1. Image magic rejected before inspect_local_media runs.
    async def spawn_jpeg(*args, cwd, **kwargs):
        (Path(cwd) / "media.jpg").write_bytes(b"\xff\xd8\xff\xe0" + b"\x00" * 64)
        stream = asyncio.StreamReader()
        stream.feed_data((json.dumps({"type": "result", "files": [{"path": "media.jpg"}]}) + "\n").encode())
        stream.feed_eof()
        return SimpleNamespace(returncode=0, stdin=Mock(write=Mock(), drain=AsyncMock(), close=Mock()), stdout=stream, wait=AsyncMock(return_value=0), kill=Mock())

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn_jpeg)
    with pytest.raises(RuntimeError, match="image or non-video payload"):
        await yt.download("https://93.184.216.34/avatar.jpg", tmp_path / "avatar.mkv", "best")
    assert inspect_mock.await_count == 0

    # 2. ValueError from inspect_local_media converted cleanly to RuntimeError (non_video).
    async def spawn_corrupt(*args, cwd, **kwargs):
        (Path(cwd) / "media.bin").write_bytes(b"\x00\x01\x02\x03" * 32)
        stream = asyncio.StreamReader()
        stream.feed_data((json.dumps({"type": "result", "files": [{"path": "media.bin"}]}) + "\n").encode())
        stream.feed_eof()
        return SimpleNamespace(returncode=0, stdin=Mock(write=Mock(), drain=AsyncMock(), close=Mock()), stdout=stream, wait=AsyncMock(return_value=0), kill=Mock())

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn_corrupt)
    with pytest.raises(RuntimeError, match="playable public video file"):
        await yt.download("https://93.184.216.34/bad.bin", tmp_path / "bad.mkv", "best")
    assert inspect_mock.await_count == 1


def test_ytdlp_worker_emits_download_mode_in_progress_events(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    events = []
    monkeypatch.setattr(worker, "emit_event", lambda ev, payload, **kw: events.append((ev, dict(payload))))
    monkeypatch.setattr(worker, "_load_media_registry", lambda: None)

    class StubGuardedDL:
        def __init__(self, opts):
            self.opts = opts
            self.recorded_meta = {}
            self.recorded_formats = []
            self.deferred_merge_files = ()
            self._download_mode = ""

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def download(self, urls):
            hook = self.opts["progress_hooks"][0]
            self._download_mode = "hls-native"
            hook(
                {
                    "status": "downloading",
                    "filename": "media.mp4",
                    "downloaded_bytes": 1024,
                    "total_bytes": 4096,
                    "speed": 2048.0,
                    "eta": 2,
                    "fragment_index": 1,
                    "fragment_count": 4,
                }
            )
            hook(
                {
                    "status": "finished",
                    "filename": "media.mp4",
                    "downloaded_bytes": 4096,
                    "total_bytes": 4096,
                    "download_mode": "ranged-4",
                }
            )
            (tmp_path / "media.mp4").write_bytes(b"\x00\x00\x00\x18ftypisom" + b"\x00" * 32)
            return 0

    worker._run_download(StubGuardedDL, {"url": "https://93.184.216.34/v.mp4", "height": "best", "reserve": 0})
    progress_events = [p for ev, p in events if ev == "progress"]
    assert len(progress_events) == 2
    assert progress_events[0]["download_mode"] == "hls-native"
    assert progress_events[1]["download_mode"] == "ranged-4"
    for key in ("status", "downloaded_bytes", "total_bytes", "speed", "eta", "fragment_index", "fragment_count", "filename"):
        assert key in progress_events[0]


def test_pervertium_registry_policy_and_dedup():
    www_url = "https://www.pervertium.com/videos/8670/sample-clip/"
    apex_url = "https://pervertium.com/videos/8670/sample-clip"
    tracking_url = "http://m.pervertium.com/videos/8670/sample-clip/?utm_source=tg&fbclid=abc"
    other_url = "https://www.pervertium.com/videos/2997/another-clip/"

    assert "pervertium.com" in mr.TIER3_KVS_DOMAINS
    assert "pervertium.com" in mr.ALL_EXTRACTOR_DOMAINS
    assert "pervertium.com" not in ea._KVS_FALLBACK_DOMAINS
    assert mr.classify_host_tier(www_url) == "tier3_kvs"
    assert mr.classify_host_tier(apex_url) == "tier3_kvs"
    assert mr.is_known_extractor_url(www_url) is True
    assert mr.looks_like_collection_url(www_url) is False
    assert mr.host_matches("evilpervertium.com", mr.TIER3_KVS_DOMAINS) is False

    www_policy = mr.get_host_policy(www_url)
    assert www_policy == mr.HostPolicy(
        tier="tier3_kvs",
        range_connections=4,
        concurrent_fragments=6,
        referer="https://www.pervertium.com/",
        origin="https://www.pervertium.com",
    )
    apex_policy = mr.get_host_policy(apex_url)
    assert apex_policy == mr.HostPolicy(
        tier="tier3_kvs",
        range_connections=4,
        concurrent_fragments=6,
        referer="https://pervertium.com/",
        origin="https://pervertium.com",
    )

    assert mr.canonicalize_dedup_url(www_url) == ("pervertium.com", "/videos/8670/sample-clip", "")
    assert mr.dedup_url_key(www_url) == mr.dedup_url_key(apex_url) == mr.dedup_url_key(tracking_url)
    assert mr.dedup_url_key(www_url) != mr.dedup_url_key(other_url)


def test_kvs_get_file_height_parsing_and_flashvars_extraction():
    page_url = "https://www.pervertium.com/videos/8670/sample-clip/"
    stream_url = "https://www.pervertium.com/get_file/1/546d77e9e8124247e7bc87909ccf6194/8000/8670/8670.mp4/?v-acctoken=tok1"
    pixel_url = "https://www.pervertium.com/get_file/1/02bcef2b883f84907a3e1cf86d603900/8000/8670/8670.mp4/?v-acctoken=tok2"
    page_html = (
        '<meta property="og:title" content="Sample KVS Clip"/>'
        "<script>var flashvars = {"
        "license_code: '$624178720592748', "
        f"event_reporting2: '{pixel_url}', "
        f"video_url: '{stream_url}', "
        "preview_url: 'https://www.pervertium.com/contents/videos_screenshots/8000/8670/preview.jpg', "
        "preview_height1: '720'"
        "};</script>"
    )

    parsed = ea.extract_html5_or_kvs_sources(page_html, page_url)
    assert parsed["title"] == "Sample KVS Clip"
    assert [f["url"] for f in parsed["formats"]] == [stream_url]
    # Must not hallucinate height=546 from the MD5 hex segment in /get_file/...
    assert "height" not in parsed["formats"][0]
    assert parsed["formats"][0]["format_id"] == "http-0"

    # Bucket/ID digits (2000, 2997) must also not be mistaken for video height; explicit suffixes/labels still work.
    edge_html = (
        "<script>var flashvars = {"
        "video_url: 'https://www.pervertium.com/get_file/1/64e994d550bc24f8b3018e089cc8e71d/2000/2997/2997.mp4/?v-acctoken=a', "
        "video_alt_url: 'https://www.pervertium.com/get_file/1/64e994d550bc24f8b3018e089cc8e71d/2000/2997/2997_720p.mp4/?v-acctoken=b', "
        "video_alt_url2: 'https://www.pervertium.com/get_file/1/64e994d550bc24f8b3018e089cc8e71d/2000/2997/2997_1080.mp4/?v-acctoken=c', "
        "video_alt_url3: 'https://www.pervertium.com/get_file/1/64e994d550bc24f8b3018e089cc8e71d/2000/2997/2997_hq.mp4/?v-acctoken=d', "
        "video_alt_url3_text: '480p'"
        "};</script>"
    )
    edge = ea.extract_html5_or_kvs_sources(edge_html, "https://www.pervertium.com/videos/2997/edge/")
    heights_by_suffix = {f["url"].split("?")[0].rsplit("/", 2)[-2]: f.get("height") for f in edge["formats"]}
    assert heights_by_suffix == {
        "2997.mp4": None,
        "2997_hq.mp4": 480,
        "2997_720p.mp4": 720,
        "2997_1080.mp4": 1080,
    }

    ie = ea.KvsHtml5AdapterIE()
    ie.set_downloader(_dummy_ydl())
    ie._download_webpage = lambda *a, **kw: page_html.replace("pervertium.com", "porntrex.com")
    info = ie._real_extract("https://porntrex.com/videos/8670/sample-clip/")
    assert info["http_headers"]["Referer"] == "https://porntrex.com/"
    assert "height" not in info["formats"][0]


def test_erome_album_policy_dedup_and_reserved_paths():
    album_www = "https://www.erome.com/a/MHQQW0wt"
    album_apex = "https://erome.com/a/MHQQW0wt/"
    album_track = "http://www.erome.com/a/MHQQW0wt?utm_source=tg"
    album_other = "https://www.erome.com/a/Sfre0hSh"
    cdn_item = "https://v92-sbg.erome.com/9752/MHQQW0wt/asAxkVoR_720p.mp4"

    assert mr.looks_like_collection_url(album_www) is True
    assert mr.looks_like_collection_url(album_apex) is True
    for route in ("/explore", "/search?q=test", "/login", "/register", "/contact", "/terms", "/privacy", "/dmca"):
        assert mr.looks_like_collection_url(f"https://www.erome.com{route}") is False
    # Public profiles are gated by BunnyShield HTTP 403 JS challenge; keep unrouted as collections.
    assert mr.looks_like_collection_url("https://www.erome.com/Justgoon") is False

    expected_policy = mr.HostPolicy(
        tier="tier2_tube",
        range_connections=1,
        concurrent_fragments=4,
        referer="https://www.erome.com/",
        origin="https://www.erome.com",
    )
    assert mr.get_host_policy(album_www) == expected_policy
    assert mr.get_host_policy(album_apex) == expected_policy
    assert mr.get_host_policy(cdn_item) == expected_policy
    assert mr.host_matches("evilerome.com", ("erome.com",)) is False

    assert mr.canonicalize_dedup_url(album_www) == ("erome.com", "/a/MHQQW0wt", "")
    assert mr.dedup_url_key(album_www) == mr.dedup_url_key(album_apex) == mr.dedup_url_key(album_track)
    assert mr.dedup_url_key(album_www) != mr.dedup_url_key(album_other)

    # GenericIE emits duplicate entries for page + lightgallery <source> tags; URL dedup collapses them.
    e1 = {"extractor": "generic", "id": "MHQQW0wt-1", "url": cdn_item}
    e2 = {"extractor": "generic", "id": "MHQQW0wt-2", "url": cdn_item}
    assert mr.dedup_url_key(e1["url"]) == mr.dedup_url_key(e2["url"])


def test_squirting_world_registry_policy_dedup_and_hls_extraction():
    apex_url = "https://squirting.world/videos/9447/sample-clip/"
    www_url = "https://www.squirting.world/videos/9447/sample-clip"
    tracking_url = "http://squirting.world/videos/9447/sample-clip/?utm_source=tg&fbclid=xyz"
    other_url = "https://squirting.world/videos/45023/another-clip/"

    assert "squirting.world" in mr.TIER3_KVS_DOMAINS
    assert "squirting.world" in mr.ALL_EXTRACTOR_DOMAINS
    assert "squirting.world" not in ea._KVS_FALLBACK_DOMAINS
    assert mr.classify_host_tier(apex_url) == "tier3_kvs"
    assert mr.classify_host_tier(www_url) == "tier3_kvs"
    assert mr.is_known_extractor_url(apex_url) is True
    assert mr.looks_like_collection_url(apex_url) is False
    assert mr.looks_like_collection_url("https://squirting.world/categories/danish/") is False
    assert mr.host_matches("evilsquirting.world", mr.TIER3_KVS_DOMAINS) is False

    assert mr.get_host_policy(apex_url) == mr.HostPolicy(
        tier="tier3_kvs",
        range_connections=4,
        concurrent_fragments=6,
        referer="https://squirting.world/",
        origin="https://squirting.world",
    )
    assert mr.get_host_policy(www_url) == mr.HostPolicy(
        tier="tier3_kvs",
        range_connections=4,
        concurrent_fragments=6,
        referer="https://www.squirting.world/",
        origin="https://www.squirting.world",
    )

    assert mr.canonicalize_dedup_url(apex_url) == ("squirting.world", "/videos/9447/sample-clip", "")
    assert mr.dedup_url_key(apex_url) == mr.dedup_url_key(www_url) == mr.dedup_url_key(tracking_url)
    assert mr.dedup_url_key(apex_url) != mr.dedup_url_key(other_url)

    # Mocked KVS /get_video/ HLS page: must not hallucinate height from MD5 hash and keeps <source> HLS last.
    gv_url = "https://squirting.world/get_video/video/1/546d77e9e8124247e7bc87909ccf6194/9000/9447/9447.mp4/index.m3u8"
    unsigned_url = "https://video.squirting.world/vod/squirting/9000/9447/9447_hls/index.m3u8"
    page_html = (
        '<meta property="og:title" content="Sample Squirt Clip"/>'
        '<script type="application/ld+json">'
        '{"@type":"VideoObject","name":"Sample Squirt Clip","duration":"PT3M23S",'
        f'"thumbnailUrl":"https://squirting.world/contents/videos_screenshots/9000/9447/preview.jpg","contentUrl":"{unsigned_url}"}}'
        "</script>"
        f'<video id="video-id-kvs" controls><source src="{gv_url}" type="application/x-mpegURL" /></video>'
    )
    parsed = ea.extract_html5_or_kvs_sources(page_html, apex_url)
    assert parsed["title"] == "Sample Squirt Clip"
    assert parsed["duration"] == 203.0
    assert parsed["formats"][-1]["url"] == gv_url
    assert parsed["formats"][-1]["protocol"] == "m3u8_native"
    assert "height" not in parsed["formats"][-1]


# ---------------------------------------------------------------------------
# 6. 24-Site Compatibility Expansion, Bunkr Audit, vk.ru Alias, RexPornIE & KVS Fixes
# ---------------------------------------------------------------------------


def test_expanded_registry_policies_mirrors_and_bunkr_sx():
    # Bunkr audit: bunkr.sx added and synced between media_registry and filehost_extractors.
    assert mr.BUNKR_DOMAINS == fe.BUNKR_DOMAINS
    assert "bunkr.sx" in mr.BUNKR_DOMAINS
    assert len(mr.BUNKR_DOMAINS) == 31
    assert fe.BunkrAlbumIE.suitable("https://bunkr.sx/a/LPrahwbu")
    assert fe.BunkrIE.suitable("https://bunkr.sx/f/bJ4urNailtbua")
    assert mr.looks_like_collection_url("https://bunkr.sx/a/LPrahwbu") is True
    assert mr.looks_like_collection_url("https://bunkr.sx/f/bJ4urNailtbua") is False
    assert mr.canonicalize_mirror_host("bunkr.sx") == "bunkr.cr"
    assert mr.dedup_url_key("https://bunkr.sx/f/bJ4urNailtbua") == mr.dedup_url_key("https://bunkr.cr/f/bJ4urNailtbua")
    assert mr.get_host_policy("https://bunkr.sx/f/bJ4urNailtbua").range_connections == 2
    assert mr.get_host_policy("https://bunkr.sx/f/bJ4urNailtbua").referer == "https://bunkr.cr/"

    # vk.ru alias unified cleanly with vk.com and vkvideo.ru.
    assert "vk.ru" in mr.TIER4_SOCIAL_DOMAINS
    assert "vk.ru" in mr.ALL_EXTRACTOR_DOMAINS
    assert mr.classify_host_tier("https://vk.ru/video-22822305_456241864") == "tier4_social"
    assert mr.is_known_extractor_url("https://vk.ru/video-22822305_456241864") is True
    assert mr.canonicalize_mirror_host("m.vk.ru") == "vk.com"
    vk_keys = {
        mr.dedup_url_key("https://vk.com/video-22822305_456241864"),
        mr.dedup_url_key("https://vk.ru/video-22822305_456241864"),
        mr.dedup_url_key("https://m.vk.ru/video-22822305_456241864?utm_source=tg"),
        mr.dedup_url_key("https://vkvideo.ru/video-22822305_456241864"),
    }
    assert len(vk_keys) == 1

    # Newly added Tier 2 tube hosts.
    for host in ("rexporn.pro", "fullporn.to", "youjizz.com", "xbabe.com", "noodlemagazine.com"):
        assert host in mr.TIER2_TUBE_DOMAINS
        assert host in mr.ALL_EXTRACTOR_DOMAINS
        assert mr.classify_host_tier(f"https://{host}/sample") == "tier2_tube"
        assert mr.is_known_extractor_url(f"https://{host}/sample") is True
        assert mr.host_matches(f"evil{host}", mr.TIER2_TUBE_DOMAINS) is False

    # xbabe.com requires canonical Referer/Origin (otherwise CDN serves a ~3 MB trailer clip).
    xbabe_policy = mr.HostPolicy(
        tier="tier2_tube",
        range_connections=8,
        concurrent_fragments=6,
        referer="https://xbabe.com/",
        origin="https://xbabe.com",
    )
    assert mr.get_host_policy("https://xbabe.com/videos/sample/") == xbabe_policy
    assert mr.get_host_policy("https://www.xbabe.com/videos/sample/") == xbabe_policy

    # Newly added Tier 3 KVS hosts.
    for host in ("josporn.net", "camstreams.tv", "hdzog.com", "tubedupe.com", "vxxx.com"):
        assert host in mr.TIER3_KVS_DOMAINS
        assert host in mr.ALL_EXTRACTOR_DOMAINS
        assert mr.classify_host_tier(f"https://{host}/video/1/demo") == "tier3_kvs"
        policy = mr.get_host_policy(f"https://{host}/video/1/demo")
        assert policy.referer == f"https://{host}/"
        assert policy.origin == f"https://{host}"
        assert mr.host_matches(f"evil{host}", mr.TIER3_KVS_DOMAINS) is False

    # Only josporn.net and tubedupe.com need KvsHtml5AdapterIE; the others use built-in yt-dlp extractors.
    assert "josporn.net" in ea._KVS_FALLBACK_DOMAINS
    assert "tubedupe.com" in ea._KVS_FALLBACK_DOMAINS
    for host in ("camstreams.tv", "hdzog.com", "vxxx.com"):
        assert host not in ea._KVS_FALLBACK_DOMAINS

    # BunnyShield JS challenge markers classify cleanly as js_wall.
    assert mr.classify_media_error("HTTP 403 CDN-Challenge: true BunnyShield")["category"] == "js_wall"
    assert mr.classify_media_error("shield-challenge.js")["category"] == "js_wall"
    assert mr.classify_media_error("Establishing a secure connection ...")["category"] == "js_wall"

    bunny_html = "<html><head><title>Establishing a secure connection ...</title><script src='/shield-challenge.js'></script></head></html>"
    with pytest.raises(ea.ExtractorError, match="Cloudflare/JS challenge"):
        ea._check_js_wall(bunny_html, "pimpbunny.com")

    # Footer Cloudflare precursor beacon (>16 KiB offset) must NOT false-positive as a JS wall.
    clean_html = ("<html><body>" + ("x" * 20000) + "<script>var u='/cdn-cgi/challenge-platform/scripts/precursor/main.js';</script></body></html>")
    ea._check_js_wall(clean_html, "RexPorn")


def test_rexporn_adapter_extraction_and_error_handling():
    page_html = (
        '<meta property="og:image" content="https://rexporn.pro/static/sample.jpg"/>'
        "<h1>Sample RexPorn Scene</h1>"
        '<div id="sync" data-id="21174" data-s="194" '
        'data-q="2160p;h4k;UHD&nbsp;4K;9000000;1798253950;SIG4K,'
        "1080p;h1080;FHD&nbsp;1080p;4758750;1798253950;SIG1080,"
        "720p;h720;HD&nbsp;720p;550625;1798253950;SIG720,"
        "480p;h480;HQ&nbsp;480p;338125;1798253950;SIG480,"
        '240p;h240;LQ&nbsp;240p;175625;1798253950;SIG240" '
        'data-t="157" data-n="d6" data-r="1"></div>'
    )
    ie = ea.RexPornIE()
    ie.set_downloader(_dummy_ydl())
    ie._download_webpage = lambda *a, **kw: page_html

    info = ie._real_extract("https://www.rexporn.pro/watch/13109")
    assert info["id"] == "13109"
    assert info["title"] == "Sample RexPorn Scene"
    assert info["thumbnail"] == "https://rexporn.pro/static/sample.jpg"
    assert info["webpage_url"] == "https://rexporn.pro/watch/13109"
    assert info["http_headers"]["Referer"] == "https://rexporn.pro/watch/13109"
    assert [f["height"] for f in info["formats"]] == [240, 480, 720, 1080, 2160]
    assert info["formats"][2]["url"] == "https://d6.vstor.top/whpvid/1798253950/SIG720/21000/21174/21174.mp4"
    assert info["formats"][3]["url"] == "https://d6.vstor.top/whpvid/1798253950/SIG1080/21000/21174/21174_1080p.mp4"
    assert info["formats"][4]["url"] == "https://d6.vstor.top/whpvid/1798253950/SIG4K/21000/21174/21174_4k.mp4"

    # Registration order places RexPorn ahead of KvsHtml5Adapter and Generic.
    fake_ydl = _dummy_ydl()
    fake_ydl._ies = {"Generic": SimpleNamespace(ie_key=lambda: "Generic")}
    ea.register_engine_adapters(fake_ydl)
    keys = list(fake_ydl._ies.keys())
    assert keys.index("RexPorn") < keys.index("KvsHtml5Adapter") < keys.index("Generic")

    # Reject invalid server node (prevents host injection out of *.vstor.top).
    ie._download_webpage = lambda *a, **kw: page_html.replace('data-n="d6"', 'data-n="evil.com/x"')
    with pytest.raises(ea.ExtractorError, match="incomplete or invalid"):
        ie._real_extract("https://rexporn.pro/watch/13109")

    # Missing #sync container fails cleanly.
    ie._download_webpage = lambda *a, **kw: "<html><title>Empty</title></html>"
    with pytest.raises(ea.ExtractorError, match="Could not locate public video metadata"):
        ie._real_extract("https://rexporn.pro/watch/13109")

    # HTTP 404, HTTP 403, and JS challenge raise clean expected ExtractorErrors.
    class _HttpErr(Exception):
        def __init__(self, status):
            self.status = status

    def _raise_404(*a, **kw):
        raise ea.ExtractorError("HTTP 404", cause=_HttpErr(404))

    def _raise_403(*a, **kw):
        raise ea.ExtractorError("HTTP 403", cause=_HttpErr(403))

    ie._download_webpage = _raise_404
    with pytest.raises(ea.ExtractorError, match="not found or removed"):
        ie._real_extract("https://rexporn.pro/watch/99999999")

    ie._download_webpage = _raise_403
    with pytest.raises(ea.ExtractorError, match="access forbidden"):
        ie._real_extract("https://rexporn.pro/watch/13109")

    ie._download_webpage = lambda *a, **kw: "<html><title>Just a moment...</title></html>"
    with pytest.raises(ea.ExtractorError, match="Cloudflare/JS challenge"):
        ie._real_extract("https://rexporn.pro/watch/13109")


def test_kvs_url_unescape_height_boundary_and_token_rank_fixes():
    # Semicolon-less HTML5 legacy entity `&times` inside `&timestamp=` must not become `×tamp=`.
    raw_q_url = "https://www.example.com/get_stream/11966-720.mp4?md5=abc&timestamp=1798248605&label=a&amp;b"
    assert ea._unescape_html_url(raw_q_url) == "https://www.example.com/get_stream/11966-720.mp4?md5=abc&timestamp=1798248605&label=a&b"
    assert ea.decode_kvs_url("https://www.example.com/v.mp4?a=1&timestamp=99") == "https://www.example.com/v.mp4?a=1&timestamp=99"

    # Digit-boundary height extraction must skip 5-digit video IDs (11966) and pick 720.
    assert ea._extract_height_from_label("/get_stream/11966-720.mp4") == 720
    assert ea._extract_height_from_label("/228703_embed_360p.mp4") == 360
    assert ea._extract_height_from_label("/video/999999/clip.mp4") == 0

    # Mocked josporn.net page: tokenized KVS video_url must beat untokenized JSON-LD contentUrl at 720p.
    tok_url = "https://josporn.net/get_file/5/77253160eb26b3834b1fb1a0d504f021/468000/468396/468396_720p.mp4/?v-acctoken=TOK123"
    bare_url = "https://josporn.net/get_file/5/77253160eb26b3834b1fb1a0d504f021/468000/468396/468396_720p.mp4/"
    josporn_html = (
        '<meta property="og:title" content="JosPorn Sample"/>'
        "<script>var flashvars = {"
        "license_code: '$488487716116064', "
        f"video_url: '{tok_url}'"
        "};</script>"
        '<script type="application/ld+json">'
        f'{{"@type":"VideoObject","name":"JosPorn Sample","contentUrl":"{bare_url}"}}'
        "</script>"
    )
    ie = ea.KvsHtml5AdapterIE()
    ie.set_downloader(_dummy_ydl())
    ie._download_webpage = lambda *a, **kw: josporn_html
    info_jp = ie._real_extract("https://josporn.net/sex-video-online/sample-clip-2026")
    assert info_jp["title"] == "JosPorn Sample"
    assert info_jp["formats"][-1]["url"] == tok_url
    assert info_jp["formats"][-1]["height"] == 720
    assert info_jp["http_headers"]["Referer"] == "https://josporn.net/"

    # Mocked tubedupe.com page: KvsHtml5AdapterIE captures video_alt_url (720p) alongside 360p embed.
    td_360 = "https://tubedupe.com/get_file/1/aaa/228000/228703/228703_embed_360p.mp4/?br=300"
    td_hd = "https://tubedupe.com/get_file/1/bbb/228000/228703/228703.mp4/?br=1292&timestamp=123"
    tubedupe_html = (
        "<title>Urgent Affairs</title>"
        "<script>var flashvars = {"
        "license_code: '$520290317165287', "
        f"video_url: '{td_360}', video_url_text: '360p', "
        f"video_alt_url: '{td_hd}', video_alt_url_text: '720p'"
        "};</script>"
    )
    ie._download_webpage = lambda *a, **kw: tubedupe_html
    info_td = ie._real_extract("https://tubedupe.com/video/228703/urgent-affairs2/")
    assert info_td["title"] == "Urgent Affairs"
    assert info_td["formats"][-1]["url"] == td_hd
    assert info_td["formats"][-1]["height"] == 720
    assert info_td["http_headers"]["Referer"] == "https://tubedupe.com/"
