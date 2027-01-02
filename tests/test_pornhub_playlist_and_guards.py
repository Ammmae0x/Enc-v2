"""Regression tests for pornhub_extractor: bounded reader, ASCII page param, get_media path match, playlist unescaping."""

from __future__ import annotations

import importlib.util
import io
import subprocess
import sys
from pathlib import Path

import pytest
from yt_dlp import YoutubeDL
from yt_dlp.utils import ExtractorError


def _load_ph():
    mod_path = Path(__file__).resolve().parents[1] / "bot" / "utils" / "pornhub_extractor.py"
    spec = importlib.util.spec_from_file_location("pornhub_extractor_compat_test", str(mod_path))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["pornhub_extractor_compat_test"] = mod
    spec.loader.exec_module(mod)
    return mod


def test_pornhub_isolated_import_under_python_I():
    mod_path = Path(__file__).resolve().parents[1] / "bot" / "utils" / "pornhub_extractor.py"
    proc = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            (
                "import importlib.util; "
                f"s = importlib.util.spec_from_file_location('ph_iso', {str(mod_path)!r}); "
                "m = importlib.util.module_from_spec(s); s.loader.exec_module(m); "
                "assert hasattr(m, 'PornHubIE') and hasattr(m, 'PornHubPlaylistIE')"
            ),
        ],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 0, proc.stderr


def test_bounded_webpage_reader_enforces_readline_and_readinto():
    ph = _load_ph()
    closed = []

    class _TrackBuf(io.BytesIO):
        def close(self):
            closed.append(True)
            super().close()

    r1 = ph._BoundedWebpageReader(_TrackBuf(b"z" * 200 + b"\n"), limit=10)
    assert r1.readline(0) == b""
    assert r1.readline(6) == b"zzzzzz"
    with pytest.raises(ExtractorError, match="limit"):
        r1.readline(10)
    assert closed

    closed.clear()
    r2 = ph._BoundedWebpageReader(_TrackBuf(b"w" * 200), limit=10)
    assert r2.readinto(bytearray(0)) == 0
    buf = bytearray(6)
    assert r2.readinto(buf) == 6
    assert buf == b"wwwwww"
    with pytest.raises(ExtractorError, match="limit"):
        r2.readinto(bytearray(10))
    assert closed


def test_pornhub_playlist_unescapes_href_and_title():
    ph = _load_ph()
    ydl = YoutubeDL({"quiet": True, "cachedir": False})
    pl = ph.PornHubPlaylistIE(ydl)
    entries = pl._extract_entries(
        '<div class="container">'
        '<a href="/view_video.php?viewkey=ph123456&amp;pkey=999" title="Tom &amp; Jerry"></a>'
        "</div>",
        "pornhub.com",
    )
    assert len(entries) == 1
    assert entries[0]["url"] == "https://www.pornhub.com/view_video.php?viewkey=ph123456&pkey=999"
    assert entries[0]["title"] == "Tom & Jerry"
    assert entries[0]["ie_key"] == "PornHub"


def test_pornhub_profile_ignores_unicode_superscript_page_param():
    ph = _load_ph()
    ydl = YoutubeDL({"quiet": True, "cachedir": False})
    prof = ph.PornHubProfileIE(ydl)
    seen_urls = []

    def _fake_collect(tab_url, **_kw):
        seen_urls.append(tab_url)
        return "Alice"

    prof._collect_tab_entries = _fake_collect
    with pytest.raises(ExtractorError, match="No videos found"):
        prof._real_extract("https://www.pornhub.com/model/alice?page=²")
    assert seen_urls
    assert "page=" in seen_urls[0]


def test_pornhub_get_media_matches_path_not_query_substring():
    ph = _load_ph()
    ydl = YoutubeDL({"quiet": True, "cachedir": False})
    ie = ph.PornHubIE(ydl)
    ie._login = lambda _host: None
    cdn_url = "https://cdn.example.test/video_720p.mp4?ref=/video/get_media"
    html_page = (
        "<html><head><title>Clip</title></head><body>"
        '<script>var flashvars_1 = {"video_title":"Clip","video_duration":10,'
        f'"mediaDefinitions":[{{"videoUrl":"{cdn_url}","quality":"720","format":"mp4"}}]'
        "};</script></body></html>"
    )
    urlh = type("U", (), {"url": "https://www.pornhub.com/view_video.php?viewkey=ph123456"})()
    ie._download_webpage_handle = lambda *_a, **_kw: (html_page, urlh)
    ie._download_json = lambda *_a, **_kw: (_ for _ in ()).throw(
        AssertionError("Direct CDN URL containing /video/get_media in query must not trigger get_media API call")
    )
    info = ie._real_extract("https://www.pornhub.com/view_video.php?viewkey=ph123456")
    assert any(f["url"] == cdn_url for f in info["formats"])
