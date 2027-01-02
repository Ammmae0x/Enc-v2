"""Regression tests for engine_adapters: bounded readline/readinto, MPD filtering/codecs, PMVHaven/Chibisafe/Coomer/RexPorn guards."""

from __future__ import annotations

import importlib.util
import io
import subprocess
import sys
from pathlib import Path

import pytest
from yt_dlp import YoutubeDL
from yt_dlp.utils import ExtractorError


def _load_adapters():
    mod_path = Path(__file__).resolve().parents[1] / "bot" / "utils" / "engine_adapters.py"
    spec = importlib.util.spec_from_file_location("engine_adapters_compat_test", str(mod_path))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["engine_adapters_compat_test"] = mod
    spec.loader.exec_module(mod)
    return mod


def test_engine_adapters_isolated_import_under_python_I():
    mod_path = Path(__file__).resolve().parents[1] / "bot" / "utils" / "engine_adapters.py"
    proc = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            (
                "import importlib.util; "
                f"s = importlib.util.spec_from_file_location('ea_iso', {str(mod_path)!r}); "
                "m = importlib.util.module_from_spec(s); s.loader.exec_module(m); "
                "assert hasattr(m, '_parse_non_drm_mpd') and hasattr(m, 'PmvHavenIE')"
            ),
        ],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 0, proc.stderr


def test_bounded_response_reader_enforces_readline_and_readinto():
    ea = _load_adapters()
    closed = []

    class _TrackBuf(io.BytesIO):
        def close(self):
            closed.append(True)
            super().close()

    r1 = ea._BoundedResponseReader(_TrackBuf(b"x" * 200 + b"\n"), limit=10)
    assert r1.readline(0) == b""
    assert r1.readline(6) == b"xxxxxx"
    with pytest.raises(ExtractorError, match="limit"):
        r1.readline(10)
    assert closed

    closed.clear()
    r2 = ea._BoundedResponseReader(_TrackBuf(b"y" * 200), limit=10)
    assert r2.readinto(bytearray(0)) == 0
    buf = bytearray(6)
    assert r2.readinto(buf) == 6
    assert buf == b"yyyyyy"
    with pytest.raises(ExtractorError, match="limit"):
        r2.readinto(bytearray(10))
    assert closed


def test_parse_non_drm_mpd_skips_non_av_tags_audio_codecs_and_guards_unicode_bw():
    ea = _load_adapters()
    mpd_xml = """<?xml version="1.0"?>
    <MPD xmlns="urn:mpeg:dash:schema:mpd:2011" mediaPresentationDuration="PT10S">
      <Period>
        <AdaptationSet contentType="text" mimeType="text/vtt">
          <Representation id="sub1" bandwidth="1000"><BaseURL>https://cdn.example/subs/en.vtt</BaseURL></Representation>
        </AdaptationSet>
        <AdaptationSet contentType="image" mimeType="image/jpeg">
          <Representation id="thumb1" bandwidth="5000"><BaseURL>https://cdn.example/thumbs/sheet.jpg</BaseURL></Representation>
        </AdaptationSet>
        <AdaptationSet>
          <Representation id="a1" codecs="mp4a.40.2" bandwidth="128000"><BaseURL>https://cdn.example/media/audio_stream</BaseURL></Representation>
        </AdaptationSet>
        <AdaptationSet mimeType="video/mp4">
          <Representation id="v1" codecs="avc1.640028" width="1280" height="720" bandwidth="²">
            <BaseURL>https://cdn.example/media/video_720.mp4</BaseURL>
          </Representation>
        </AdaptationSet>
      </Period>
    </MPD>"""
    fmts, dur, is_drm, has_seg = ea._parse_non_drm_mpd(mpd_xml, "https://cdn.example/m.mpd")
    assert dur == 10.0 and is_drm is False and has_seg is False
    ids = {f["format_id"]: f for f in fmts}
    assert "mpd-sub1" not in ids
    assert "mpd-thumb1" not in ids
    assert ids["mpd-a1"]["vcodec"] == "none"
    assert ids["mpd-a1"]["acodec"] == "mp4a.40.2"
    assert ids["mpd-a1"]["ext"] == "m4a"
    assert ids["mpd-v1"]["vcodec"] == "avc1.640028"
    assert "tbr" not in ids["mpd-v1"]

    # Period-level SegmentTemplate must be flagged as segmented rather than direct.
    mpd_pseg = """<MPD><Period><SegmentTemplate media="seg_$Number$.m4s"/><AdaptationSet mimeType="video/mp4"><Representation id="v1"><BaseURL>https://cdn.example/v.mp4</BaseURL></Representation></AdaptationSet></Period></MPD>"""
    fmts_s, _, _, has_seg_s = ea._parse_non_drm_mpd(mpd_pseg, "https://cdn.example/m.mpd")
    assert fmts_s == [] and has_seg_s is True

    # Negative control: DRM manifest remains blocked.
    mpd_drm = """<MPD><Period><AdaptationSet><ContentProtection schemeIdUri="urn:uuid:edef8ba9-79d6-4ace-a3c8-27dcd51d21ed"/><Representation id="v1"><BaseURL>https://cdn.example/v.mp4</BaseURL></Representation></AdaptationSet></Period></MPD>"""
    assert ea._parse_non_drm_mpd(mpd_drm, "https://cdn.example/m.mpd") == ([], None, True, False)


def test_pmvhaven_handles_nonlist_hlsvariants():
    ea = _load_adapters()
    ydl = YoutubeDL({"quiet": True, "cachedir": False})
    pmv = ea.PmvHavenIE(ydl)
    pmv._download_json = lambda *_a, **_kw: {
        "success": True,
        "data": {"title": "clip", "hlsVariants": 42, "videoUrl": "https://cdn.example/v.mp4"},
    }
    info = pmv._real_extract("https://pmvhaven.com/videos/507f1f77bcf86cd799439011")
    assert [f["url"] for f in info["formats"]] == ["https://cdn.example/v.mp4"]


def test_chibisafe_accepts_extensionless_title_rejects_audio_and_guards_html_ssrf():
    ea = _load_adapters()
    ydl = YoutubeDL({"quiet": True, "cachedir": False})
    cs = ea.ChibisafeAlbumIE(ydl)

    res = cs._parse_api_album(
        {
            "files": [
                {"url": "/files/abc.mp4", "original": "Episode 1", "mimetype": ""},
                {"url": "/files/fake.mp4", "original": "track.mp3", "mimetype": ""},
                {"url": {"bad": 1}, "original": "bad.mp4", "mimetype": ""},
            ]
        },
        "safe.moe",
        "alb1",
    )
    assert res is not None
    assert len(res["entries"]) == 1
    assert res["entries"][0]["title"] == "Episode 1"
    assert res["entries"][0]["ext"] == "mp4"

    # HTML fallback must reject loopback/private SSRF links while keeping public links.
    cs2 = ea.ChibisafeAlbumIE(ydl)
    cs2._download_json = lambda *_a, **_kw: None
    cs2._download_webpage = lambda *_a, **_kw: (
        "<title>Album</title>"
        '<a href="http://127.0.0.1/secret.mp4">Local</a>'
        '<a href="https://cdn.safe.moe/pub.mp4">Public</a>'
    )
    html_res = cs2._real_extract("https://safe.moe/a/alb1")
    assert [e["url"] for e in html_res["entries"]] == ["https://cdn.safe.moe/pub.mp4"]


def test_coomer_and_rexporn_guard_unicode_digits_and_quote_user_id():
    ea = _load_adapters()
    ydl = YoutubeDL({"quiet": True, "cachedir": False})

    ck = ea.CoomerKemonoPostIE(ydl)
    ck._download_json = lambda *_a, **_kw: {
        "post": {
            "title": "Post",
            "file": {"path": "/ab/clip.mp4", "name": "clip.mp4"},
        }
    }
    info = ck._real_extract("https://coomer.st/onlyfans/user/alice%20bob/post/123?att=²")
    assert info["webpage_url"] == "https://coomer.st/onlyfans/user/alice%20bob/post/123"

    info_uni = ck._real_extract("https://coomer.st/onlyfans/user/alice bob/post/123")
    assert info_uni["webpage_url"] == "https://coomer.st/onlyfans/user/alice%20bob/post/123"

    rp = ea.RexPornIE(ydl)
    rp._download_webpage = lambda *_a, **_kw: '<div id="sync" data-id="²" data-n="s1" data-q="720p;h;l;b;123;sig"></div>'
    with pytest.raises(ExtractorError, match="incomplete or invalid"):
        rp._real_extract("https://rexporn.pro/watch/123")

    rp2 = ea.RexPornIE(ydl)
    rp2._download_webpage = lambda *_a, **_kw: '<div id="sync" data-id="2000" data-n="s1" data-q="720p;h;l;b;²;sig"></div>'
    with pytest.raises(ExtractorError, match="No playable public video"):
        rp2._real_extract("https://rexporn.pro/watch/2000")
