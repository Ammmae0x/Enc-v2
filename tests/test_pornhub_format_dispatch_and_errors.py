"""Regression tests for PornHub format hints, relative get_media, JS var parsing, TV fallback errors, and cookie cleanup."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from bot.utils import ytdlp_worker

_VK = "syn0000000099"
_URL = f"https://www.pornhub.com/view_video.php?viewkey={_VK}"


def _make_guarded_dl(yt_dlp):
    from yt_dlp.networking._urllib import RedirectHandler, UrllibRH

    cls = ytdlp_worker._make_guarded_cls(
        RedirectHandler, UrllibRH, yt_dlp.YoutubeDL, height_cap=None, mode="download"
    )
    opts = ytdlp_worker._base_ydl_opts({"url": _URL})
    opts["quiet"] = True
    opts["no_warnings"] = True
    return cls(opts)


def _flashvars_page(defs: list[dict], *, vk: str = _VK) -> str:
    fv = {
        "video_title": "Neutral Synthetic Clip",
        "video_duration": 90,
        "link_url": f"https://www.pornhub.com/view_video.php?viewkey={vk}",
        "mediaDefinitions": defs,
    }
    return (
        '<html><head><meta name="twitter:title" content="Neutral Synthetic Clip"></head>'
        f"<body><script>var flashvars_1 = {json.dumps(fv)};</script></body></html>"
    )


def _run_ie(yt_dlp, responder, *, url: str = _URL):
    with _make_guarded_dl(yt_dlp) as ydl:
        ie = ydl.get_info_extractor("PornHub")
        ie._download_webpage_handle = lambda u, vid, *a, **kw: responder("webpage", u, kw)
        ie._download_json = lambda u, vid, *a, **kw: responder("json", u, kw)
        ie._extract_m3u8_formats = lambda u, *a, **kw: [
            {"url": u, "format_id": "hls-720", "ext": "mp4", "height": 720}
        ]
        ie._extract_mpd_formats = lambda u, *a, **kw: [
            {"url": u, "format_id": "dash-720", "ext": "mp4", "height": 720}
        ]
        return ie._real_extract(url), ydl


def test_pornhub_format_field_dispatches_extensionless_hls_mpd_and_sets_mp4_ext():
    yt_dlp = pytest.importorskip("yt_dlp")
    page = _flashvars_page(
        [
            {"format": "hls", "videoUrl": "https://cdn.example.test/hls/master?tok=1", "quality": "720"},
            {"format": "mpd", "videoUrl": "https://cdn.example.test/dash/manifest?tok=2", "quality": "720"},
            {"format": "mp4", "videoUrl": "https://cdn.example.test/download/stream?tok=3", "quality": "480"},
        ]
    )
    info, _ = _run_ie(yt_dlp, lambda _k, u, _kw: (page, SimpleNamespace(url=u, headers={})))
    fmt_ids = {f.get("format_id") for f in info["formats"]}
    assert {"hls-720", "dash-720"}.issubset(fmt_ids)
    mp4_fmts = [f for f in info["formats"] if "download/stream" in f["url"]]
    assert mp4_fmts and mp4_fmts[0].get("ext") == "mp4"


def test_pornhub_relative_first_party_get_media_resolved_and_foreign_rejected():
    yt_dlp = pytest.importorskip("yt_dlp")
    page = _flashvars_page(
        [
            {"format": "mp4", "videoUrl": f"/video/get_media?s=sig_{_VK}", "quality": ["720"]},
            {"format": "mp4", "videoUrl": "//foreign.example.test/video/get_media?s=bad", "quality": ["720"]},
        ]
    )
    seen_json_urls: list[str] = []

    def resp(kind, u, kw):
        if kind == "webpage":
            return page, SimpleNamespace(url=u, headers={})
        seen_json_urls.append(u)
        return [{"videoUrl": "https://cdn.example.test/stream/hls?s=ok", "quality": "720", "format": "hls"}]

    info, _ = _run_ie(yt_dlp, resp)
    assert seen_json_urls == [f"https://www.pornhub.com/video/get_media?s=sig_{_VK}"]
    assert info["formats"][0]["format_id"] == "hls-720"


def test_pornhub_js_vars_keeps_plus_and_semicolon_inside_quotes():
    yt_dlp = pytest.importorskip("yt_dlp")
    signed = "https://cdn.example.test/clip_720p.mp4?sig=abc+def;v=1"
    part_a = "https://cdn.example.test/clip_720p.mp4?sig="
    part_b = "abc+def;v=1"
    page = (
        '<html><head><meta name="twitter:title" content="Quoted JS Vars"></head><body>'
        f'<script>var media_part = "{part_a}"; var media_0 = media_part + "{part_b}";</script>'
        "</body></html>"
    )
    info, _ = _run_ie(yt_dlp, lambda _k, u, _kw: (page, SimpleNamespace(url=u, headers={})))
    assert any(f["url"] == signed for f in info["formats"])


@pytest.mark.parametrize("status", [401, 403, 429, 503])
def test_pornhub_tv_fallback_propagates_http_errors_instead_of_layout_changed(status):
    from yt_dlp.networking.exceptions import HTTPError as YdlHTTPError
    from yt_dlp.utils import ExtractorError

    yt_dlp = pytest.importorskip("yt_dlp")
    calls = [0]

    def resp(_kind, u, _kw):
        calls[0] += 1
        if calls[0] == 1:
            return "<html><head><title>Changed</title></head><body><div>empty</div></body></html>", SimpleNamespace(url=u, headers={})
        http_err = YdlHTTPError(
            SimpleNamespace(status=status, reason=f"HTTP {status}", url=u, headers={}, close=lambda: None)
        )
        raise ExtractorError(f"HTTP Error {status}", cause=http_err, expected=True)

    with pytest.raises(ExtractorError, match=str(status)):
        _run_ie(yt_dlp, resp)


@pytest.mark.parametrize("status", [403, 429, 503])
def test_pornhub_get_media_propagates_http_error_when_no_formats_exist(status):
    from yt_dlp.networking.exceptions import HTTPError as YdlHTTPError
    from yt_dlp.utils import ExtractorError

    yt_dlp = pytest.importorskip("yt_dlp")
    page = _flashvars_page(
        [{"format": "mp4", "videoUrl": f"https://www.pornhub.com/video/get_media?s=sig_{_VK}", "quality": ["720"]}]
    )
    seen_fatal: list[bool] = []

    def resp(kind, u, kw):
        if kind == "webpage":
            return page, SimpleNamespace(url=u, headers={})
        seen_fatal.append(bool(kw.get("fatal", True)))
        http_err = YdlHTTPError(
            SimpleNamespace(status=status, reason=f"HTTP {status}", url=u, headers={}, close=lambda: None)
        )
        raise ExtractorError(f"HTTP Error {status}", cause=http_err, expected=True)

    with pytest.raises(ExtractorError, match=str(status)):
        _run_ie(yt_dlp, resp)
    assert seen_fatal == [True]


def test_pornhub_tv_fallback_clears_platform_cookie_on_exit():
    from yt_dlp.utils import ExtractorError

    yt_dlp = pytest.importorskip("yt_dlp")
    with _make_guarded_dl(yt_dlp) as ydl:
        ie = ydl.get_info_extractor("PornHub")
        ie._download_webpage_handle = lambda u, vid, *a, **kw: (
            "<html><body>empty</body></html>",
            SimpleNamespace(url=u, headers={}),
        )
        with pytest.raises(ExtractorError):
            ie._real_extract(_URL)
        tv_cookies = [c for c in ydl.cookiejar if c.name == "platform" and c.value == "tv"]
    assert tv_cookies == []


@pytest.mark.parametrize("status", [401, 403, 429, 503])
def test_first_party_metadata_denial_does_not_try_other_format_endpoints(status):
    from yt_dlp.networking.exceptions import HTTPError as YdlHTTPError
    from yt_dlp.utils import ExtractorError

    yt_dlp = pytest.importorskip("yt_dlp")
    page = _flashvars_page([
        {"format": "mp4", "videoUrl": f"/video/get_media?s=synthetic_{i}", "quality": "720"}
        for i in range(3)
    ])
    calls = []

    def respond(kind, url, _kwargs):
        if kind == "webpage":
            return page, SimpleNamespace(url=url, headers={})
        calls.append(url)
        http_err = YdlHTTPError(SimpleNamespace(
            status=status, reason=f"HTTP {status}", url=url,
            headers={"Retry-After": "120"}, close=lambda: None,
        ))
        raise ExtractorError(f"HTTP Error {status}", cause=http_err, expected=True)

    with pytest.raises(ExtractorError, match=str(status)):
        _run_ie(yt_dlp, respond)
    assert len(calls) == 1
