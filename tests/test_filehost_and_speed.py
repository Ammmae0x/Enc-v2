"""Offline unit and loopback integration tests for Gofile, Filester, Bunkr, keep-alive pooling, and ranged downloads."""

from __future__ import annotations

import base64
import hashlib
import http.server
import json
import os
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from bot.utils import filehost_extractors as fe
from bot.utils import ytdlp_utils as yt
from bot.utils import ytdlp_worker as worker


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
# 1. Gofile extractor
# ---------------------------------------------------------------------------


def test_gofile_salt_extraction_and_wt_formula():
    obf_js = r"var x = '\x31\x32\x61\x66\x30\x35\x36\x64\x61\x63\x65\x61\x30\x62';"
    assert fe._extract_gofile_salt(obf_js) == "12af056dacea0b"
    assert fe._extract_gofile_salt("const salt = 'abcdef12345678';") == "abcdef12345678"
    wt = fe.compute_gofile_wt("UA_X", "en-US", "TOK_A", "12af056dacea0b", now=1798106400)
    assert wt == "384379ef6432260e61046c3928d12980da3f6842813d1944a23f7c4c2673e95c"


def test_gofile_single_folder_subfolder_and_error_handling():
    fe._clear_gofile_cache()
    cookies_set = []

    def _make_ie(params=None, responses=None):
        ie = fe.GofileIE()
        ie.set_downloader(SimpleNamespace(params=params or {}, cookiejar=None))
        ie._set_cookie = lambda domain, name, value, **kw: cookies_set.append((domain, name, value))

        def fake_json(url, vid, note="", **kw):
            key = url.split("?", 1)[0]
            res = responses[key]
            if callable(res):
                return res(url, kw)
            if isinstance(res, Exception):
                raise res
            return res

        ie._download_json = fake_json
        ie._download_webpage = lambda *a, **kw: r"'\x31\x32\x61\x66\x30\x35\x36\x64\x61\x63\x65\x61\x30\x62'"
        return ie

    # 1. Single video file scopes accountToken cookie to .gofile.io (never in http_headers).
    ie = _make_ie(
        responses={
            "https://api.gofile.io/accounts": {"status": "ok", "data": {"token": "GF_SECRET_TOK"}},
            "https://api.gofile.io/contents/GF1": {
                "status": "ok",
                "data": {
                    "canAccess": True,
                    "id": "GF1",
                    "type": "file",
                    "name": "clip.mp4",
                    "mimetype": "video/mp4",
                    "size": 12345,
                    "createTime": 1700000000,
                    "link": "https://store1.gofile.io/download/web/clip.mp4",
                },
            },
        }
    )
    info = ie._real_extract("https://gofile.io/d/GF1")
    assert info["ext"] == "mp4"
    assert info["webpage_url"] == "https://gofile.io/d/GF1"
    assert "Cookie" not in info["http_headers"]
    assert "GF_SECRET_TOK" not in json.dumps(info)
    assert (".gofile.io", "accountToken", "GF_SECRET_TOK") in cookies_set

    # 2. Nested folder with extract_flat skips images and creates distinct ?gofile_item= URLs.
    folder_resp = {
        "status": "ok",
        "data": {
            "canAccess": True,
            "id": "FLD1",
            "type": "folder",
            "name": "Album",
            "children": {
                "img1": {"id": "img1", "type": "file", "name": "pic.jpg", "mimetype": "image/jpeg", "link": "https://s.gofile.io/p.jpg"},
                "vid1": {"id": "vid1", "type": "file", "name": "one.mp4", "mimetype": "video/mp4", "link": "https://s.gofile.io/1.mp4", "createTime": 100},
                "sub1": {"id": "sub1", "type": "folder", "name": "Nested", "children": {}},
            },
        },
    }
    sub_resp = {
        "status": "ok",
        "data": {
            "canAccess": True,
            "id": "sub1",
            "type": "folder",
            "name": "Nested",
            "children": {
                "vid2": {"id": "vid2", "type": "file", "name": "two.mkv", "mimetype": "video/x-matroska", "link": "https://s.gofile.io/2.mkv", "createTime": 200},
            },
        },
    }
    ie_flat = _make_ie(
        params={"extract_flat": "in_playlist"},
        responses={
            "https://api.gofile.io/contents/FLD1": folder_resp,
            "https://api.gofile.io/contents/sub1": sub_resp,
        },
    )
    pl = ie_flat._real_extract("https://gofile.io/d/FLD1")
    assert pl["_type"] == "playlist"
    assert [e["id"] for e in pl["entries"]] == ["vid1", "vid2"]
    assert pl["entries"][0]["url"] == "https://gofile.io/d/FLD1?gofile_item=vid1"
    assert pl["entries"][1]["url"] == "https://gofile.io/d/FLD1?gofile_item=vid2"

    # Resolving a single ?gofile_item= returns fresh direct link.
    item_info = _make_ie(
        responses={
            "https://api.gofile.io/contents/FLD1": folder_resp,
            "https://api.gofile.io/contents/sub1": sub_resp,
        }
    )._real_extract("https://gofile.io/d/FLD1?gofile_item=vid2")
    assert item_info["id"] == "vid2"
    assert item_info["ext"] == "mkv"
    assert item_info["url"] == "https://s.gofile.io/2.mkv"

    # 3. Password-protected, not-found, and auto-refresh on error-notPremium.
    ie_pw = _make_ie(responses={"https://api.gofile.io/contents/PW": {"status": "error-passwordRequired"}})
    with pytest.raises(fe.ExtractorError, match="password-protected"):
        ie_pw._real_extract("https://gofile.io/d/PW")

    ie_404 = _make_ie(responses={"https://api.gofile.io/contents/GONE": {"status": "error-notFound"}})
    with pytest.raises(fe.ExtractorError, match="not found or expired"):
        ie_404._real_extract("https://gofile.io/d/GONE")

    calls = {"contents": 0, "accounts": 0}

    def _acc_fn(url, kw):
        calls["accounts"] += 1
        return {"status": "ok", "data": {"token": f"TOK_{calls['accounts']}"}}

    def _cnt_fn(url, kw):
        calls["contents"] += 1
        if calls["contents"] == 1:
            return {"status": "error-notPremium"}
        return {
            "status": "ok",
            "data": {"canAccess": True, "id": "R1", "type": "file", "name": "ok.mp4", "mimetype": "video/mp4", "link": "https://s.gofile.io/ok.mp4"},
        }

    ie_retry = _make_ie(
        responses={
            "https://api.gofile.io/accounts": _acc_fn,
            "https://api.gofile.io/contents/R1": _cnt_fn,
        }
    )
    assert ie_retry._real_extract("https://gofile.io/d/R1")["url"] == "https://s.gofile.io/ok.mp4"
    assert calls["contents"] == 2 and calls["accounts"] == 1


# ---------------------------------------------------------------------------
# 2. Filester extractor
# ---------------------------------------------------------------------------


def test_filester_download_fallback_and_non_video_rejection():
    ie = fe.FilesterIE()
    ie.set_downloader(_dummy_ydl())
    ie._download_webpage = lambda *a, **kw: '<title>My Clip.mp4 | filester.me</title><meta property="og:title" content="My Clip.mp4">'

    seen_endpoints = []

    def _fake_json(url, vid, note="", **kw):
        seen_endpoints.append(url)
        if url.endswith("/download"):
            raise fe.ExtractorError("HTTP 500")
        return {"server": "https://fsc2.cdn.cr", "file": "abc-123.mp4", "token": "FS_TOK", "name": "My Clip.mp4"}

    ie._download_json = _fake_json
    info = ie._real_extract("https://filester.si/d/LcdSoO8")
    assert seen_endpoints == [
        "https://filester.si/v2/api/public/download",
        "https://filester.si/v2/api/public/view",
    ]
    assert info["webpage_url"] == "https://filester.si/d/LcdSoO8"
    assert info["url"] == "https://fsc2.cdn.cr/v2/abc-123.mp4?token=FS_TOK&download=true&n=My%20Clip.mp4"
    assert info["http_headers"]["Referer"] == "https://filester.si/"

    # Non-video files are rejected cleanly.
    ie._download_webpage = lambda *a, **kw: "<title>archive.zip | filester.me</title>"
    ie._download_json = lambda *a, **kw: {"server": "https://fsc2.cdn.cr", "file": "abc.zip", "token": "T", "name": "archive.zip"}
    with pytest.raises(fe.ExtractorError, match="does not contain a video"):
        ie._real_extract("https://filester.si/d/ZipSlug")


# ---------------------------------------------------------------------------
# 3. Bunkr album + single + mirror domains
# ---------------------------------------------------------------------------


def test_bunkr_mirror_domains_and_collection_detection():
    assert yt._BUNKR_DOMAINS == frozenset(fe.BUNKR_DOMAINS)
    for domain in fe.BUNKR_DOMAINS:
        album_url = f"https://{domain}/a/OVYFJK06"
        file_url = f"https://{domain}/f/aEyw1E1jOSNrg"
        vid_url = f"https://{domain}/v/aEyw1E1jOSNrg"
        assert fe.BunkrAlbumIE.suitable(album_url), domain
        assert fe.BunkrIE.suitable(file_url), domain
        assert fe.BunkrIE.suitable(vid_url), domain
        assert yt.looks_like_collection_url(album_url) is True, domain
        assert yt.looks_like_collection_url(file_url) is False, domain
    assert yt.looks_like_collection_url("https://example.com/a/not-bunkr") is False


def test_bunkr_album_pagination_filters_videos_and_ignores_scripts():
    page1 = """
    <html><head><title>Demo Album | Bunkr</title></head><body>
    <h1>Demo Album</h1>
    <div class="relative group/item theItem" title="clip1.mp4">
      <span class="type-Video"></span>
      <p class="truncate theName text-center">clip1.mp4</p>
      <span class="theDate">13:20:14 04/11/2026</span>
      <a href="/f/VID1"></a>
    </div>
    <div class="relative group/item theItem" title="photo.jpg">
      <span class="type-Image"></span>
      <p class="truncate theName text-center">photo.jpg</p>
      <a href="/f/IMG1"></a>
    </div>
    <a href="/a/ALB1?page=2">2</a>
    <script>var tpl = '<a href="/f/' + slug + '"></a>';</script>
    </body></html>
    """
    page2 = """
    <html><body>
    <div class="relative group/item theItem" title="clip1.mp4">
      <span class="type-Video"></span>
      <p class="truncate theName text-center">clip1.mp4</p>
      <a href="/f/VID1"></a>
    </div>
    <div class="relative group/item theItem" title="clip2.mkv">
      <span class="type-Video"></span>
      <p class="truncate theName text-center">clip2.mkv</p>
      <a href="/f/VID2"></a>
    </div>
    </body></html>
    """
    ie = fe.BunkrAlbumIE()
    ie.set_downloader(SimpleNamespace(params={"playlistend": 10}))
    ie._download_album_page = lambda url, *a, **kw: page2 if "page=2" in url else page1
    pl = ie._real_extract("https://bunkr.cr/a/ALB1")
    assert pl["title"] == "Demo Album"
    assert [e["id"] for e in pl["entries"]] == ["VID1", "VID2"]
    assert pl["entries"][0]["upload_date"] == "20261104"
    assert pl["entries"][0]["url"] == "https://bunkr.cr/f/VID1"

    # Album with only images raises clear error.
    only_img = '<div class="theItem"><span class="type-Image"></span><a href="/f/IMG1"></a></div>'
    ie_empty = fe.BunkrAlbumIE()
    ie_empty.set_downloader(_dummy_ydl())
    ie_empty._download_album_page = lambda *a, **kw: only_img
    with pytest.raises(fe.ExtractorError, match="No video files found"):
        ie_empty._real_extract("https://bunkr.cr/a/EMPTY")


def test_bunkr_single_sign_api_vs_xor_and_referer():
    # 1. Current sign API flow
    page_sign = r'''
    <title>Test Video.mp4 | Bunkr</title>
    <script>
      var jsCDN = "https:\/\/c3wi-b.cdn.cr\/storage\/media\/abc.mp4";
      var jsType = "video\/mp4";
      var signUrl = "https:\/\/glb-apisign.cdn.cr\/sign";
    </script>
    '''
    ie = fe.BunkrIE()
    ie.set_downloader(_dummy_ydl())
    ie._download_webpage = lambda *a, **kw: page_sign
    ie._download_json = lambda url, *a, **kw: {"token": "BTK", "ex": 123456}
    info = ie._real_extract("https://bunkr.cr/v/abcSlug")
    assert info["webpage_url"] == "https://bunkr.cr/v/abcSlug"
    assert info["url"] == "https://c3wi-b.cdn.cr/storage/media/abc.mp4?token=BTK&ex=123456"
    assert info["http_headers"]["Referer"] == "https://bunkr.cr/"

    # 2. Legacy /api/vs XOR decryption flow
    ts = 1798110000
    raw_media = "https://cdn.bunkr.si/legacy.mp4"
    key = f"SECRET_KEY_{ts // 3600}".encode()
    enc = base64.b64encode(bytes(b ^ key[i % len(key)] for i, b in enumerate(raw_media.encode()))).decode()
    assert fe.decrypt_bunkr_vs_url(enc, ts) == raw_media

    ie_vs = fe.BunkrIE()
    ie_vs.set_downloader(_dummy_ydl())
    ie_vs._download_webpage = lambda *a, **kw: '<title>Legacy.mp4 | Bunkr</title><div data-file-id="999"></div>'
    ie_vs._download_json = lambda *a, **kw: {"encrypted": True, "timestamp": ts, "url": enc}
    vs_info = ie_vs._real_extract("https://bunkr.si/f/legSlug")
    assert vs_info["url"] == raw_media


# ---------------------------------------------------------------------------
# 4. Loopback ranged multi-connection downloader & keep-alive pooling
# ---------------------------------------------------------------------------


def test_ranged_downloader_integrity_fallbacks_and_ssrf(tmp_path, monkeypatch):
    yt_dlp = pytest.importorskip("yt_dlp")
    from yt_dlp.networking._urllib import RedirectHandler, UrllibRH

    payload = (b"0123456789ABCDEF" * 65536) + b"TAIL-CHECK"  # > 1 MiB
    expected_sha = hashlib.sha256(payload).hexdigest()
    state = {"mode": "ok", "range_hits": 0, "conn_count": 0}
    lock = threading.Lock()

    class RangeHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            if self.path == "/redir-local":
                self.send_response(302)
                self.send_header("Location", "http://127.0.0.1/blocked")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            rng = self.headers.get("Range")
            with lock:
                mode = state["mode"]
            if mode == "no_range":
                self.send_response(200)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                try:
                    self.wfile.write(payload)
                except (BrokenPipeError, ConnectionResetError):
                    pass
                return
            if mode == "throttle" and rng and rng != "bytes=0-0":
                self.send_response(429)
                self.send_header("Retry-After", "0")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if rng and rng.startswith("bytes="):
                s_str, e_str = rng[6:].split("-", 1)
                start = int(s_str)
                end = int(e_str) if e_str else len(payload) - 1
                end = min(end, len(payload) - 1)
                body = payload[start : end + 1]
                with lock:
                    state["range_hits"] += 1
                self.send_response(206)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Range", f"bytes {start}-{end}/{len(payload)}")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            return

    class CountingServer(http.server.ThreadingHTTPServer):
        def process_request(self, request, client_address):
            with lock:
                state["conn_count"] += 1
            return super().process_request(request, client_address)

    srv = CountingServer(("127.0.0.1", 0), RangeHandler)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()

    monkeypatch.setattr(worker, "authorize", lambda u: (_ for _ in ()).throw(PermissionError("blocked")) if "/blocked" in u else None)
    orig_cwd = os.getcwd()
    try:
        os.chdir(tmp_path)
        GuardedDL = worker._make_guarded_cls(RedirectHandler, UrllibRH, yt_dlp.YoutubeDL, height_cap=None, mode="download")
        with GuardedDL(worker._base_ydl_opts({})) as ydl:
            # 1. Parallel ranged 206 assembly byte-for-byte integrity + contiguous slicing + monotonic progress
            progress = []
            ydl.add_progress_hook(progress.append)
            out_file = tmp_path / "ok.mp4"
            res = worker._download_ranged_http(
                ydl,
                str(out_file),
                {"url": f"http://127.0.0.1:{port}/file.mp4", "ext": "mp4"},
                range_connections=4,
                threshold_bytes=512 * 1024,
                buffer_size=65536,
                reserve=0,
                chunk_size=131072,
            )
            assert res == (True, True)
            assert hashlib.sha256(out_file.read_bytes()).hexdigest() == expected_sha
            # Contiguous partitioning: 1 probe + 4 worker slices (not 8+ tiny chunks).
            assert state["range_hits"] == 5
            dl_bytes = [p["downloaded_bytes"] for p in progress]
            assert dl_bytes == sorted(dl_bytes)
            assert progress[-1]["status"] == "finished"
            assert progress[-1]["downloaded_bytes"] == len(payload)
            assert progress[-1]["total_bytes"] == len(payload)

            # 2. Fallback when server ignores Range (returns 200)
            state["mode"] = "no_range"
            assert worker._download_ranged_http(
                ydl,
                str(tmp_path / "norange.mp4"),
                {"url": f"http://127.0.0.1:{port}/file.mp4", "ext": "mp4"},
                range_connections=4,
                threshold_bytes=512 * 1024,
                buffer_size=65536,
                reserve=0,
                chunk_size=262144,
            ) is None
            assert ydl._last_ranged_throttled is False

            # 3. Fallback on HTTP 429 throttle + removes partial .part + strips http_chunk_size in GuardedDL.dl
            state["mode"] = "throttle"
            throttle_target = tmp_path / "throttled.mp4"
            assert worker._download_ranged_http(
                ydl,
                str(throttle_target),
                {"url": f"http://127.0.0.1:{port}/file.mp4", "ext": "mp4"},
                range_connections=4,
                threshold_bytes=512 * 1024,
                buffer_size=65536,
                reserve=0,
                chunk_size=262144,
            ) is None
            assert ydl._last_ranged_throttled is True
            assert not Path(f"{throttle_target}.part").exists()

            seen_chunk_param = []
            ydl._range_connections = 4
            ydl._range_threshold_bytes = 512 * 1024
            ydl.params["http_chunk_size"] = 10 << 20
            with patch.object(
                yt_dlp.YoutubeDL,
                "dl",
                lambda self, *a, **kw: seen_chunk_param.append(self.params.get("http_chunk_size")) or True,
            ):
                assert ydl.dl(str(throttle_target), {"url": f"http://127.0.0.1:{port}/file.mp4", "ext": "mp4", "protocol": "http"}) is True
            assert seen_chunk_param == [None]
            assert ydl.params["http_chunk_size"] == 10 << 20

            # 4. SSRF redirect block aborts immediately with PermissionError (no fallback)
            state["mode"] = "ok"
            with pytest.raises(PermissionError):
                worker._download_ranged_http(
                    ydl,
                    str(tmp_path / "ssrf.mp4"),
                    {"url": f"http://127.0.0.1:{port}/redir-local", "ext": "mp4"},
                    range_connections=4,
                    threshold_bytes=512 * 1024,
                    buffer_size=65536,
                    reserve=0,
                    chunk_size=262144,
                )

            # 5. Low disk headroom aborts cleanly with OSError
            fake_fs = SimpleNamespace(f_bavail=1, f_frsize=4096)
            with (
                patch.object(os, "statvfs", return_value=fake_fs),
                pytest.raises(OSError, match="Insufficient disk headroom"),
            ):
                worker._download_ranged_http(
                    ydl,
                    str(tmp_path / "disk.mp4"),
                    {"url": f"http://127.0.0.1:{port}/file.mp4", "ext": "mp4"},
                    range_connections=4,
                    threshold_bytes=512 * 1024,
                    buffer_size=65536,
                    reserve=1 << 20,
                    chunk_size=262144,
                )

            # 6. Keep-alive connection reuse: 4 sequential small GETs share 1 TCP connection
            from yt_dlp.networking import Request

            before_conns = state["conn_count"]
            for _ in range(4):
                with ydl.urlopen(Request(f"http://127.0.0.1:{port}/small", headers={"Range": "bytes=0-15"})) as r:
                    assert len(r.read()) == 16
            assert state["conn_count"] - before_conns <= 1
    finally:
        os.chdir(orig_cwd)
        srv.shutdown()
        srv.server_close()
        th.join(timeout=5.0)


def test_tuning_helpers_and_secret_scrubbing(monkeypatch):
    from bot.utils import telemetry

    monkeypatch.delenv("YTDLP_RANGE_CONNECTIONS", raising=False)
    monkeypatch.setattr(telemetry, "read_container_memory", lambda **_: {"pressure_pct": 20.0, "available_bytes": 768 << 20})
    assert yt.effective_range_connections() == 4

    monkeypatch.setenv("YTDLP_BUFFER_SIZE", "99999999")
    assert yt.effective_buffer_size() == 1048576
    monkeypatch.setenv("YTDLP_BUFFER_SIZE", "1024")
    assert yt.effective_buffer_size() == 65536
    monkeypatch.setenv("YTDLP_HTTP_CHUNK_SIZE", "1024")
    assert yt.effective_http_chunk_size() == 1 << 20
    monkeypatch.setenv("YTDLP_RANGE_THRESHOLD_BYTES", "10")
    assert yt.effective_range_threshold_bytes() == 1 << 20

    monkeypatch.setattr(telemetry, "read_container_memory", lambda **_: {"pressure_pct": 93.0, "available_bytes": 64 << 20})
    assert yt.effective_range_connections(6) == 1

    raw = "https://cdn.example.com/v.mp4?accountToken=GF_TOK_99&token=T_88&ex=99999&viewkey=abc"
    for fn in (lambda s: yt._scrub_worker_text(s), lambda s: worker._sanitize_detail(s)):
        scrubbed = fn(raw)
        assert "GF_TOK_99" not in scrubbed
        assert "T_88" not in scrubbed
        assert "99999" not in scrubbed
        assert "viewkey=abc" in scrubbed


def test_bunkr_album_continues_past_image_only_page_and_stops_on_repeat():
    page1_images_only = """
    <html><head><title>Mixed Album | Bunkr</title></head><body>
    <h1>Mixed Album</h1>
    <div class="theItem"><span class="type-Image"></span><p class="theName">cover.jpg</p><a href="/f/IMG1"></a></div>
    <a href="/a/MIX1?page=2">2</a>
    <a href="/a/MIX1?page=3">3</a>
    </body></html>
    """
    page2_videos = """
    <html><body>
    <div class="theItem"><span class="type-Video"></span><p class="theName">clip.mp4</p><a href="/f/VID2"></a></div>
    <a href="/a/MIX1?page=3">3</a>
    </body></html>
    """
    ie = fe.BunkrAlbumIE()
    ie.set_downloader(_dummy_ydl({"playlistend": 10}))
    pages_hit = []

    def _fake_page(url, *a, **kw):
        pages_hit.append(url)
        if "page=2" in url:
            return page2_videos
        if "page=3" in url:
            return page2_videos  # repeated raw item page stops loop cleanly
        return page1_images_only

    ie._download_album_page = _fake_page
    pl = ie._real_extract("https://bunkr.cr/a/MIX1")
    assert [e["id"] for e in pl["entries"]] == ["VID2"]
    assert len(pages_hit) == 3

    # Empty page (zero raw items) also stops pagination cleanly.
    ie_empty_p2 = fe.BunkrAlbumIE()
    ie_empty_p2.set_downloader(_dummy_ydl({"playlistend": 10}))
    ie_empty_p2._download_album_page = lambda url, *a, **kw: "<html><body></body></html>" if "page=2" in url else page1_images_only
    with pytest.raises(fe.ExtractorError, match="No video files found"):
        ie_empty_p2._real_extract("https://bunkr.cr/a/MIX_EMPTY")


def test_bunkr_album_page_offset_and_advanced_url():
    pages = []
    ie = fe.BunkrAlbumIE()
    ie.set_downloader(_dummy_ydl({"playlistend": 1500}))

    def page(url, *args, **kwargs):
        pages.append(url)
        return ('<h1>Album</h1><div class="theItem"><span class="type-Video"></span>'
                '<a href="/f/VID2"></a></div>')

    ie._download_album_page = page
    result = ie._real_extract("https://bunkr.cr/a/MIX1?advanced=1&page=2")
    assert pages == ["https://bunkr.cr/a/MIX1?page=2"]
    assert [item["id"] for item in result["entries"]] == ["VID2"]


def test_bunkr_album_accepts_more_than_one_thousand_videos():
    ie = fe.BunkrAlbumIE()
    ie.set_downloader(_dummy_ydl({"playlistend": 1500}))
    cards = ''.join(
        f'<div class="theItem"><span class="type-Video"></span><a href="/f/V{i}"></a></div>'
        for i in range(1500)
    )
    ie._download_album_page = lambda *args, **kwargs: cards
    result = ie._real_extract("https://bunkr.cr/a/MIX1?advanced=1")
    assert len(result["entries"]) == 1500


def test_bunkr_album_out_of_range_page_is_not_silently_changed():
    ie = fe.BunkrAlbumIE()
    ie.set_downloader(_dummy_ydl())
    with pytest.raises(fe.ExtractorError, match="Bunkr page must be"):
        ie._real_extract("https://bunkr.cr/a/MIX1?page=50001")


def test_gofile_cookie_domain_boundary():
    def _cookie(domain, value, name="accountToken"):
        return SimpleNamespace(name=name, domain=domain, value=value)

    ie = fe.GofileIE()
    ie.set_downloader(SimpleNamespace(cookiejar=[_cookie("evilgofile.io", "BAD"), _cookie("gofile.io.evil.com", "BAD2")]))
    assert ie._existing_cookie_token() == ""

    for valid_domain in ("gofile.io", ".gofile.io", "store1.gofile.io"):
        ie.set_downloader(SimpleNamespace(cookiejar=[_cookie("evilgofile.io", "BAD"), _cookie(valid_domain, "GOOD")]))
        assert ie._existing_cookie_token() == "GOOD", valid_domain


def test_looks_like_collection_url_without_yt_dlp(monkeypatch):
    import sys

    monkeypatch.setitem(sys.modules, "yt_dlp", None)
    monkeypatch.setitem(sys.modules, "bot.utils.filehost_extractors", None)
    assert yt.looks_like_collection_url("https://bunkr.cr/a/OVYFJK06") is True
    assert yt.looks_like_collection_url("https://bunkr.si/f/aEyw1E1jOSNrg") is False
    assert yt.looks_like_collection_url("https://example.com/a/OVYFJK06") is False

