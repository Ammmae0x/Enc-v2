"""Regression tests for ytdlp_worker ranged fallback, fail-fast HTTP codes, Referer policy, keep-alive EOF, 403 items() headers, and magic sniff."""

from __future__ import annotations

import http.server
import socketserver
import threading
from types import SimpleNamespace

import pytest

from bot.utils import ytdlp_worker

_SYNTHETIC_MP4 = (
    b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2mp41"
    b"\x00\x00\x00\x08free"
    b"\x00\x00\x00\x10mdat" + (b"\x00\x11\x22\x33" * 2048)
)


class _ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def _start_srv(handler_cls):
    srv = _ThreadedHTTPServer(("127.0.0.1", 0), handler_cls)
    thr = threading.Thread(target=srv.serve_forever, daemon=True)
    thr.start()
    return srv, srv.server_address[1], thr


def _stop_srv(srv, thr):
    srv.shutdown()
    srv.server_close()
    thr.join(timeout=3.0)


def _make_guarded_dl(yt_dlp, *, range_connections: int = 2, http_chunk_size: int | None = None):
    from yt_dlp.networking._urllib import RedirectHandler, UrllibRH

    cls = ytdlp_worker._make_guarded_cls(
        RedirectHandler, UrllibRH, yt_dlp.YoutubeDL, height_cap=None, mode="download"
    )
    opts = ytdlp_worker._base_ydl_opts({"url": "https://example.test/v"})
    opts["quiet"] = True
    opts["no_warnings"] = True
    if http_chunk_size is not None:
        opts["http_chunk_size"] = http_chunk_size
    ydl = cls(opts)
    ydl._range_connections = range_connections
    return ydl


def test_ranged_etag_mismatch_strips_http_chunk_size_on_fallback(monkeypatch, tmp_path):
    yt_dlp = pytest.importorskip("yt_dlp")
    monkeypatch.setattr(ytdlp_worker, "authorize", lambda _u: None)

    class _MismatchHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            rng = self.headers.get("Range")
            if rng == "bytes=0-0":
                self.send_response(206)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Content-Range", f"bytes 0-0/{len(_SYNTHETIC_MP4)}")
                self.send_header("ETag", '"v1"')
                self.send_header("Content-Length", "1")
                self.end_headers()
                self.wfile.write(_SYNTHETIC_MP4[:1])
                return
            if rng is not None:
                self.send_response(206)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Content-Range", f"bytes 0-{len(_SYNTHETIC_MP4) - 1}/{len(_SYNTHETIC_MP4)}")
                self.send_header("ETag", '"v2"')
                self.send_header("Content-Length", str(len(_SYNTHETIC_MP4)))
                self.end_headers()
                self.wfile.write(_SYNTHETIC_MP4)
                return
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", str(len(_SYNTHETIC_MP4)))
            self.end_headers()
            self.wfile.write(_SYNTHETIC_MP4)

        def log_message(self, *args):
            return None

    srv, port, thr = _start_srv(_MismatchHandler)
    try:
        with _make_guarded_dl(yt_dlp, range_connections=2, http_chunk_size=1024) as ydl:
            ydl._range_threshold_bytes = 1024
            seen_chunk = []
            real_dl = yt_dlp.YoutubeDL.dl

            def _spy_dl(self, *a, **kw):
                seen_chunk.append(self.params.get("http_chunk_size"))
                return real_dl(self, *a, **kw)

            monkeypatch.setattr(yt_dlp.YoutubeDL, "dl", _spy_dl)
            out = tmp_path / "etag.mp4"
            ydl.dl(
                str(out),
                {"id": "e1", "url": f"http://127.0.0.1:{port}/v.mp4", "ext": "mp4", "protocol": "http", "http_headers": {}},
            )
            assert seen_chunk == [None]
            assert out.read_bytes() == _SYNTHETIC_MP4
            assert ydl.params["http_chunk_size"] == 1024
    finally:
        _stop_srv(srv, thr)


@pytest.mark.parametrize("status", [401, 404, 410])
def test_ranged_worker_terminal_http_status_fails_fast(monkeypatch, tmp_path, status):
    from yt_dlp.utils import DownloadError

    yt_dlp = pytest.importorskip("yt_dlp")
    monkeypatch.setattr(ytdlp_worker, "authorize", lambda _u: None)
    hits = [0]

    class _StatusAfterProbeHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            hits[0] += 1
            if self.headers.get("Range") == "bytes=0-0":
                self.send_response(206)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Content-Range", f"bytes 0-0/{len(_SYNTHETIC_MP4)}")
                self.send_header("Content-Length", "1")
                self.end_headers()
                self.wfile.write(_SYNTHETIC_MP4[:1])
                return
            self.send_response(status)
            self.end_headers()
            self.wfile.write(b"Denied")

        def log_message(self, *args):
            return None

    srv, port, thr = _start_srv(_StatusAfterProbeHandler)
    try:
        with _make_guarded_dl(yt_dlp, range_connections=2) as ydl:
            ydl._range_threshold_bytes = 1024
            with pytest.raises(DownloadError, match=str(status)):
                ytdlp_worker._download_ranged_http(
                    ydl,
                    str(tmp_path / f"st_{status}.mp4"),
                    {"url": f"http://127.0.0.1:{port}/gone.mp4", "http_headers": {}},
                    range_connections=2,
                    threshold_bytes=1024,
                    buffer_size=65536,
                    reserve=0,
                )
        assert hits[0] <= 3
    finally:
        _stop_srv(srv, thr)


@pytest.mark.parametrize("status", [429, 503])
def test_ranged_probe_long_retry_after_fails_fast_with_header(monkeypatch, tmp_path, status):
    from yt_dlp.networking.exceptions import HTTPError as YdlHTTPError
    from yt_dlp.utils import DownloadError

    yt_dlp = pytest.importorskip("yt_dlp")
    monkeypatch.setattr(ytdlp_worker, "authorize", lambda _u: None)

    class _LongWaitHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(status)
            self.send_header("Retry-After", "120")
            self.end_headers()

        def log_message(self, *args):
            return None

    srv, port, thr = _start_srv(_LongWaitHandler)
    try:
        with _make_guarded_dl(yt_dlp, range_connections=2) as ydl:
            with pytest.raises(DownloadError, match=str(status)) as exc_info:
                ytdlp_worker._download_ranged_http(
                    ydl,
                    str(tmp_path / f"ra_{status}.mp4"),
                    {"url": f"http://127.0.0.1:{port}/ra.mp4", "http_headers": {}},
                    range_connections=2,
                    threshold_bytes=1024,
                    buffer_size=65536,
                    reserve=0,
                )
        cause = exc_info.value.exc_info[1]
        assert isinstance(cause, YdlHTTPError)
        assert cause.status == status
        assert cause.response.headers.get("Retry-After") == "120"
    finally:
        _stop_srv(srv, thr)


def test_same_site_referer_preserved_across_apex_and_www_only_for_allowlisted():
    hdrs = ytdlp_worker._prepare_public_redirect_headers(
        {"User-Agent": "ua", "Referer": "https://freepornvideos.xxx/videos/123/slug?tok=SECRET"},
        source_url="https://www.freepornvideos.xxx/get_file/1/video.mp4",
        target_url="https://cdn7.freepornvideos.xxx/media/video.mp4",
    )
    assert hdrs == {"User-Agent": "ua", "Referer": "https://www.freepornvideos.xxx/"}

    foreign = ytdlp_worker._prepare_public_redirect_headers(
        {"User-Agent": "ua", "Referer": "https://other.example/videos/1"},
        source_url="https://www.freepornvideos.xxx/get_file/1/video.mp4",
        target_url="https://cdn7.freepornvideos.xxx/media/video.mp4",
    )
    assert foreign == {"User-Agent": "ua"}


def test_pooled_response_does_not_reuse_truncated_or_partial_connection():
    pool = ytdlp_worker._KeepAlivePool()

    class _TruncResp:
        status = 200
        reason = "OK"
        headers = {"Content-Length": "100"}
        msg = headers
        will_close = False
        length = 50
        chunked = False

        def read(self, amt=None):
            return b""

        def isclosed(self):
            return False

        def close(self):
            return None

    class _DummyConn:
        sock = object()
        closed = False

        def close(self):
            self.closed = True

    conn = _DummyConn()
    wrapped = ytdlp_worker._make_pooled_response(
        _TruncResp(), conn, pool, ("http", "a", 80), "http://a/v.mp4"
    )
    assert wrapped.read(64) == b""
    assert conn.closed is True
    assert pool.take(("http", "a", 80)) is None


def test_inspect_403_evidence_items_only_headers_reads_accept_ranges():
    from yt_dlp.networking.exceptions import HTTPError as YdlHTTPError

    class _ItemsOnlyHeaders:
        def items(self):
            return [("CF-Mitigated", "none"), ("Accept-Ranges", "none")]

    resp = SimpleNamespace(
        url="https://cdn.example.test/v.mp4",
        status=403,
        reason="Forbidden",
        headers=_ItemsOnlyHeaders(),
        read=lambda _n=-1: b"Range requests are not supported",
        close=lambda: None,
    )
    assert (
        ytdlp_worker._inspect_http_403_evidence(YdlHTTPError(resp), range_probe=True)
        == "http_403_range_unsupported"
    )


@pytest.mark.parametrize(
    "head",
    [
        b"<script>location='/challenge'</script>",
        b'<svg xmlns="http://www.w3.org/2000/svg"></svg>',
        b"BM\x00\x00\x00\x00\x00\x00",
        b"  Just a moment... please wait",
        b'{"detail": "access denied"}',
    ],
)
def test_reject_non_video_magic_bytes_catches_extended_signatures(head):
    with pytest.raises(ValueError, match="playable video"):
        ytdlp_worker._reject_non_video_magic_bytes(head)


def test_valid_fragmented_mp4_with_challenge_phrase_in_free_atom_is_accepted(tmp_path):
    import shutil
    import subprocess

    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg needed for actual neutral MP4 fixture")
    normal = tmp_path / "normal.mp4"
    decorated = tmp_path / "decorated.mp4"
    subprocess.run([
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=s=128x96:r=12:d=1",
        "-c:v", "libx264", "-threads", "1", "-movflags",
        "frag_keyframe+empty_moov+default_base_moof", str(normal),
    ], check=True, capture_output=True, timeout=15)
    payload = normal.read_bytes()
    first_box = int.from_bytes(payload[:4], "big")
    assert payload[4:8] == b"ftyp"
    note = b"Just a moment: neutral metadata"
    free_box = (8 + len(note)).to_bytes(4, "big") + b"free" + note
    decorated.write_bytes(payload[:first_box] + free_box + payload[first_box:])
    probe = subprocess.check_output([
        "ffprobe", "-v", "error", "-select_streams", "v:0", "-count_frames",
        "-show_entries", "stream=codec_name,nb_read_frames", "-of", "csv=p=0",
        str(decorated),
    ], text=True, timeout=15).strip()
    assert probe == "h264,12"
    ytdlp_worker._reject_non_video_magic_bytes(decorated.read_bytes()[:512])


@pytest.mark.parametrize("method", ["read", "readline", "readinto"])
def test_pooled_zero_length_reads_do_not_discard_real_response(method):
    import http.client

    payload = b"neutral payload\nsecond line"

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            pass

    srv, port, thr = _start_srv(Handler)
    pool = ytdlp_worker._KeepAlivePool()
    key = ("http", "127.0.0.1", port)
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
    try:
        conn.request("GET", "/neutral")
        response = conn.getresponse()
        wrapped = ytdlp_worker._make_pooled_response(
            response, conn, pool, key, f"http://127.0.0.1:{port}/neutral",
        )
        if method == "readinto":
            assert wrapped.readinto(bytearray()) == 0
        else:
            assert getattr(wrapped, method)(0) == b""
        assert not wrapped.closed
        assert wrapped.read() == payload
        assert pool.take(key) is conn
    finally:
        conn.close()
        pool.close_all()
        _stop_srv(srv, thr)


@pytest.mark.parametrize("case", ["missing_strong", "missing_lm", "weak_lm_changed", "strong_ok", "weak_lm_ok", "unversioned"])
def test_range_representation_witness_must_remain_present(monkeypatch, tmp_path, case):
    import re

    yt_dlp = pytest.importorskip("yt_dlp")
    monkeypatch.setattr(ytdlp_worker, "authorize", lambda _u: None)
    original = _SYNTHETIC_MP4
    changed = original[:32] + b"\x99" * (len(original) - 32)
    modified = "Mon, 01 Jan 2024 00:00:00 GMT"
    newer = "Mon, 01 Jan 2024 01:00:00 GMT"
    probe_headers = {
        "missing_strong": {"ETag": '"v1"'},
        "strong_ok": {"ETag": '"v1"'},
        "missing_lm": {"Last-Modified": modified},
        "weak_lm_changed": {"ETag": 'W/"v1"', "Last-Modified": modified},
        "weak_lm_ok": {"ETag": 'W/"v1"', "Last-Modified": modified},
        "unversioned": {},
    }[case]
    slice_headers = {
        "missing_strong": {},
        "missing_lm": {},
        "weak_lm_changed": {"ETag": 'W/"v1"', "Last-Modified": newer},
        "strong_ok": {"ETag": '"v1"'},
        "weak_lm_ok": {"ETag": 'W/"v1"', "Last-Modified": modified},
        "unversioned": {},
    }[case]
    invalid = case in ("missing_strong", "missing_lm", "weak_lm_changed")
    hit_if_range = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            value = self.headers.get("Range")
            m = re.fullmatch(r"bytes=(\d+)-(\d+)", value or "")
            assert m
            start, end = map(int, m.groups())
            is_probe = (start, end) == (0, 0)
            if not is_probe:
                hit_if_range.append(self.headers.get("If-Range"))
            headers = probe_headers if is_probe else slice_headers
            body = (changed if invalid and start > 0 else original)[start:end + 1]
            self.send_response(206)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Range", f"bytes {start}-{end}/{len(original)}")
            self.send_header("Content-Length", str(len(body)))
            for key, val in headers.items():
                self.send_header(key, val)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    srv, port, thr = _start_srv(Handler)
    try:
        with _make_guarded_dl(yt_dlp) as ydl:
            output = tmp_path / "witness.mp4"
            result = ytdlp_worker._download_ranged_http(
                ydl, str(output),
                {"url": f"http://127.0.0.1:{port}/witness.mp4", "http_headers": {}},
                range_connections=2, threshold_bytes=1024, buffer_size=1024,
                reserve=0, chunk_size=1024,
            )
            assert hit_if_range
            if invalid:
                assert result is None
                assert not output.exists()
                assert not (tmp_path / "witness.mp4.part").exists()
                assert ydl._last_ranged_rejected is True
            else:
                assert result == (True, True)
                assert output.read_bytes() == original
    finally:
        _stop_srv(srv, thr)
