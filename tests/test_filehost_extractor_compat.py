"""Regression tests for filehost extractors: bounded readline/readinto, malformed JSON, Bunkr covers, Filester types."""

from __future__ import annotations

import importlib.util
import io
import subprocess
import sys
from pathlib import Path

import pytest
from yt_dlp import YoutubeDL
from yt_dlp.utils import ExtractorError


def _load_filehost():
    mod_path = Path(__file__).resolve().parents[1] / "bot" / "utils" / "filehost_extractors.py"
    spec = importlib.util.spec_from_file_location("filehost_extractors_compat_test", str(mod_path))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["filehost_extractors_compat_test"] = mod
    spec.loader.exec_module(mod)
    return mod


def test_filehost_isolated_import_under_python_I():
    mod_path = Path(__file__).resolve().parents[1] / "bot" / "utils" / "filehost_extractors.py"
    proc = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            (
                "import importlib.util, pathlib; "
                f"s = importlib.util.spec_from_file_location('fe_iso', {str(mod_path)!r}); "
                "m = importlib.util.module_from_spec(s); s.loader.exec_module(m); "
                "assert hasattr(m, 'GofileIE') and hasattr(m, 'BunkrIE')"
            ),
        ],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 0, proc.stderr


def test_bounded_response_reader_enforces_readline_and_readinto():
    fe = _load_filehost()
    closed = []

    class _TrackBuf(io.BytesIO):
        def close(self):
            closed.append(True)
            super().close()

    r1 = fe._BoundedResponseReader(_TrackBuf(b"a" * 200 + b"\n"), limit=10)
    assert r1.readline(0) == b""
    assert r1.readline(6) == b"aaaaaa"
    with pytest.raises(ExtractorError, match="limit"):
        r1.readline(10)
    assert closed

    closed.clear()
    r2 = fe._BoundedResponseReader(_TrackBuf(b"b" * 200), limit=10)
    empty = bytearray(0)
    assert r2.readinto(empty) == 0
    buf = bytearray(6)
    assert r2.readinto(buf) == 6
    assert buf == b"bbbbbb"
    with pytest.raises(ExtractorError, match="limit"):
        r2.readinto(bytearray(10))
    assert closed

    # Negative control: exact-limit read succeeds without raising.
    r3 = fe._BoundedResponseReader(io.BytesIO(b"1234567890"), limit=10)
    assert r3.readline(10) == b"1234567890"
    assert r3.read(10) == b""


def test_gofile_rejects_nondict_json_and_avoids_empty_child_ids():
    fe = _load_filehost()
    ydl = YoutubeDL({"quiet": True, "cachedir": False})
    gf = fe.GofileIE(ydl)
    gf._get_guest_token = lambda _ua, force_refresh=False: "tok"
    gf._get_wt_salt = lambda _ua, force_refresh=False: "salt"
    gf._download_json = lambda *_a, **_kw: ["unexpected", "list"]
    with pytest.raises(ExtractorError, match="invalid metadata"):
        gf._fetch_content("abc", "UA")

    gf2 = fe.GofileIE(ydl)
    gf2._set_cookie = lambda *_a, **_kw: None
    gf2._fetch_content = lambda *_a, **_kw: (
        {
            "id": "folder1",
            "type": "folder",
            "name": "Folder",
            "children": {
                "c1": {"type": "file", "name": "a.mp4", "mimetype": "video/mp4", "link": "https://store1.gofile.io/a.mp4"},
                "c2": {"type": "file", "name": "b.mp4", "mimetype": "video/mp4", "link": "https://store1.gofile.io/b.mp4"},
            },
        },
        "tok",
    )
    res = gf2._real_extract("https://gofile.io/d/folder1")
    ids = [e["id"] for e in res["entries"]]
    assert len(set(ids)) == 2
    assert all("gofile_item=" not in e["webpage_url"] for e in res["entries"])


def test_filester_rejects_nonstring_tokens_audio_filename_and_empty_https_server():
    fe = _load_filehost()
    ydl = YoutubeDL({"quiet": True, "cachedir": False})

    # Non-string file/token must be rejected rather than stringified into bogus CDN URLs.
    fs_bad = fe.FilesterIE(ydl)
    fs_bad._download_webpage = lambda *_a, **_kw: "<title>clip.mp4 | filester.si</title>"
    fs_bad._request_token = lambda *_a, **_kw: {"file": {"evil": 1}, "token": ["bad"], "server": "https://", "name": "clip.mp4"}
    with pytest.raises(ExtractorError, match="download link"):
        fs_bad._real_extract("https://filester.si/d/abc123")

    # Explicit non-video file_name must not pass just because og_title mentions .mp4.
    fs_audio = fe.FilesterIE(ydl)
    fs_audio._download_webpage = lambda *_a, **_kw: "<title>trailer.mp4 | filester.si</title>"
    fs_audio._request_token = lambda *_a, **_kw: {"file": "f1.mp3", "token": "tok123", "server": "https://cn2.filester.me", "name": "song.mp3"}
    with pytest.raises(ExtractorError, match="does not contain a video file"):
        fs_audio._real_extract("https://filester.si/d/abc123")

    # Bare "https://" server falls back safely to default CDN while valid video passes.
    fs_ok = fe.FilesterIE(ydl)
    fs_ok._download_webpage = lambda *_a, **_kw: "<title>clip.mp4 | filester.si</title>"
    fs_ok._request_token = lambda *_a, **_kw: {"file": "dir/clip.mp4", "token": "tok123", "server": "https://", "name": "clip.mp4"}
    info = fs_ok._real_extract("https://filester.si/d/abc123")
    assert info["url"].startswith("https://cn1.filester.me/v2/dir/clip.mp4?token=tok123")


def test_bunkr_thumbnail_extraction_and_vs_nonfinite_timestamp():
    fe = _load_filehost()
    ydl = YoutubeDL({"quiet": True, "cachedir": False})
    bk = fe.BunkrIE(ydl)
    bk._download_webpage = lambda *_a, **_kw: (
        "<html><head><title>clip.mp4</title></head><body>"
        '<script>var jsCDN = "https://cdn.bunkr.si/clip.mp4";'
        'var jsType = "video/mp4";'
        'var videoCoverUrl = "https://cdn.bunkr.si/cover.jpg";</script></body></html>'
    )
    info = bk._real_extract("https://bunkr.si/f/clip.mp4")
    assert info["thumbnail"] == "https://cdn.bunkr.si/cover.jpg"

    for bad_ts in (float("inf"), float("nan"), True):
        bk._download_json = lambda *_a, _ts=bad_ts, **_kw: {
            "url": "AAAA",
            "encrypted": True,
            "timestamp": _ts,
        }
        assert bk._resolve_vs_api("123", "bunkr.si", "slug", "UA") is None


def test_balbums_live_api_rejects_malformed_json_shapes():
    fe = _load_filehost()
    ydl = YoutubeDL({"quiet": True, "cachedir": False})
    ba = fe.BalbumsIE(ydl)

    for payload in (["oops"], {"albums": 123}, {"albums": "bad"}):
        ba._download_json = lambda *_a, _p=payload, **_kw: _p
        with pytest.raises(ExtractorError, match="invalid"):
            ba._extract_live_api("balbums.st", "album", 10, "UA")

    for payload in ({"files": 42}, {"files": {"a": 1}}):
        ba._download_json = lambda *_a, _p=payload, **_kw: _p
        with pytest.raises(ExtractorError, match="invalid"):
            ba._extract_live_api("balbums.st", "file", 10, "UA")
