"""Deterministic offline tests for PMVHaven registry, adapters, and pagination."""

from __future__ import annotations

import importlib.util
import sys
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from yt_dlp.utils import ExtractorError

from bot.utils import engine_adapters as ea
from bot.utils import media_registry as mr
from bot.utils import ytdlp_worker as worker
from bot.web import intake

VID_A = "6b2a6274c0668e23aad9225a"
VID_B = "6b2a53fc046f16a0c577f009"
VID_C = "6991b04c41c348c71a5a5e34"
USER_ID = "6b0ab99dfc5fae129ea06d63"
PLAYLIST_ID = "6991e5a46a9c24bedb384173"


def _dummy_ydl(params=None):
    return SimpleNamespace(
        params=params or {},
        cookiejar=None,
        Styles=SimpleNamespace(EMPHASIS=""),
        _format_err=lambda msg, *a, **kw: msg,
        report_warning=lambda *a, **kw: None,
        to_screen=lambda *a, **kw: None,
    )


class _FakeHTTPError(Exception):
    def __init__(self, status: int, msg: str = "error"):
        super().__init__(msg)
        self.status = status
        self.code = status


def _http_err(status: int, msg: str = "error") -> ExtractorError:
    return ExtractorError(msg, cause=_FakeHTTPError(status, msg))


def test_pmvhaven_registry_stdlib_isolation():
    with patch.dict(sys.modules, {"yt_dlp": None}):
        spec = importlib.util.spec_from_file_location("mr_isolated", "bot/utils/media_registry.py")
        mod = importlib.util.module_from_spec(spec)
        sys.modules["mr_isolated"] = mod
        try:
            spec.loader.exec_module(mod)
            assert mod.is_known_extractor_url(f"https://pmvhaven.com/video/chinese-exgf_{VID_A}") is True
            assert mod.looks_like_collection_url(f"https://pmvhaven.com/video/chinese-exgf_{VID_A}") is False
            assert mod.looks_like_collection_url("https://pmvhaven.com/profile/CheekyGooner") is True
            assert mod.looks_like_collection_url(f"https://pmvhaven.com/playlists/{PLAYLIST_ID}") is True
            assert mod.looks_like_collection_url(f"https://pmvhaven.com/users/{USER_ID}") is True
        finally:
            sys.modules.pop("mr_isolated", None)


async def test_pmvhaven_autodetect_dedup_and_policy():
    single_urls = [
        f"https://pmvhaven.com/video/chinese-exgf_{VID_A}",
        f"https://www.pmvhaven.com/video/other-slug_{VID_A}",
        f"https://pmvhaven.com/videos/{VID_A}",
    ]
    collection_urls = [
        "https://pmvhaven.com/profile/CheekyGooner",
        "https://www.pmvhaven.com/profile/AsianDestroyer/",
        f"https://pmvhaven.com/users/{USER_ID}",
        f"https://pmvhaven.com/playlists/{PLAYLIST_ID}",
        f"https://pmvhaven.com/playlist/{PLAYLIST_ID}",
    ]

    for u in single_urls:
        det = await intake.detect_url_intake_mode(u, probe_network=True)
        assert det == {"mode": "ytdlp", "yt": True, "quality": "best", "reason": "known_host"}
    for u in collection_urls:
        det = await intake.detect_url_intake_mode(u, probe_network=True)
        assert det == {"mode": "collection", "yt": True, "quality": "best", "reason": "collection_pattern"}

    # Canonical cross-slug / cross-route dedup.
    keys = {mr.dedup_url_key(u) for u in single_urls}
    assert len(keys) == 1

    # Extractor alias normalization.
    assert mr.canonical_extractor_name("pmvhaven:profile") == "pmvhaven"
    assert mr.canonical_extractor_name("pmvhaven:playlist") == "pmvhaven"
    assert mr.canonical_extractor_name("PmvHavenCollection") == "pmvhaven"

    # HostPolicy defaults.
    pol = mr.get_host_policy(single_urls[0])
    assert pol.referer == "https://pmvhaven.com/"
    assert pol.origin == "https://pmvhaven.com"
    assert pol.range_connections == 4
    assert pol.concurrent_fragments == 6


def test_pmvhaven_single_video_extraction_and_errors():
    ie = ea.PmvHavenIE()
    ie.set_downloader(_dummy_ydl())
    ie._download_json = lambda *a, **kw: {
        "success": True,
        "data": {
            "_id": VID_A,
            "title": "Chinese EXGF",
            "uploaderUsername": "AsianDestroyer",
            "duration": "1:18",
            "durationSeconds": 78,
            "uploadDate": "2026-12-24T07:41:49.669Z",
            "thumbnailUrl": "https://cdn.example.com/thumb.webp",
            "width": 1080,
            "height": 1920,
            "fileSize": 189169222,
            "contentType": "video/mp4",
            "videoUrl": "https://pmvhavencloud.s3.eu-west-par.io.cloud.ovh.net/videos/sample.mp4",
            "hlsMasterPlaylistUrl": "https://pmvhavencloud.s3.eu-west-par.io.cloud.ovh.net/videos/sample.mp4/master.m3u8",
            "hlsVariants": [
                {
                    "resolution": "1440p",
                    "width": 810,
                    "height": 1440,
                    "bandwidth": 16192000,
                    "totalSize": 69694069,
                    "playlistUrl": "https://pmvhavencloud.s3.eu-west-par.io.cloud.ovh.net/videos/sample.mp4/1440p.m3u8",
                },
                {
                    "resolution": "720p",
                    "width": 406,
                    "height": 720,
                    "bandwidth": 2928000,
                    "totalSize": 20221114,
                    "playlistUrl": "https://pmvhavencloud.s3.eu-west-par.io.cloud.ovh.net/videos/sample.mp4/720p.m3u8",
                },
            ],
        },
    }
    res = ie._real_extract(f"https://pmvhaven.com/video/chinese-exgf_{VID_A}")
    assert res["id"] == VID_A
    assert res["title"] == "Chinese EXGF"
    assert res["uploader"] == "AsianDestroyer"
    assert res["duration"] == 78.0
    assert res["upload_date"] == "20261224"
    assert res["thumbnail"] == "https://cdn.example.com/thumb.webp"
    assert res["http_headers"]["Referer"] == "https://pmvhaven.com/"
    assert "User-Agent" in res["http_headers"]

    fmt_by_id = {f["format_id"]: f for f in res["formats"]}
    assert set(fmt_by_id) == {"source", "hls-1440p", "hls-720p"}
    assert fmt_by_id["source"]["width"] == 1080
    assert fmt_by_id["source"]["height"] == 1920
    assert fmt_by_id["source"]["filesize"] == 189169222
    assert fmt_by_id["source"]["preference"] == 1
    assert fmt_by_id["hls-720p"]["protocol"] == "m3u8_native"

    # Master HLS fallback when hlsVariants is empty.
    ie._download_json = lambda *a, **kw: {
        "success": True,
        "data": {
            "_id": VID_B,
            "title": "HLS Only",
            "duration": "1:02:03",
            "hlsMasterPlaylistUrl": "https://cdn.example.com/master.m3u8",
            "hlsVariants": [],
        },
    }
    ie._extract_m3u8_formats = lambda url, *a, **kw: [
        {"url": "https://cdn.example.com/720.m3u8", "format_id": "hls-720", "ext": "mp4", "protocol": "m3u8_native", "height": 720}
    ]
    res_hls = ie._real_extract(f"https://pmvhaven.com/videos/{VID_B}")
    assert res_hls["duration"] == 3723.0
    assert res_hls["formats"][0]["url"] == "https://cdn.example.com/720.m3u8"

    # Error handling: 404, success=false, no formats.
    def _raise_404(*a, **kw):
        raise _http_err(404, "HTTP Error 404: Not Found")

    ie._download_json = _raise_404
    with pytest.raises(ExtractorError, match="HTTP 404"):
        ie._real_extract(f"https://pmvhaven.com/videos/{VID_A}")

    ie._download_json = lambda *a, **kw: {"success": False}
    with pytest.raises(ExtractorError, match="not found or unavailable"):
        ie._real_extract(f"https://pmvhaven.com/videos/{VID_A}")

    ie._download_json = lambda *a, **kw: {"success": True, "data": {"_id": VID_A, "title": "Empty"}}
    with pytest.raises(ExtractorError, match="No video formats found") as exc_nf:
        ie._real_extract(f"https://pmvhaven.com/videos/{VID_A}")
    assert mr.classify_media_error(str(exc_nf.value))["category"] == "extractor_no_formats"


def test_pmvhaven_collection_pagination_dedup_and_limits():
    # 1. Playlist multi-page pagination + cross-page dedup.
    ie = ea.PmvHavenCollectionIE()
    ie.set_downloader(_dummy_ydl({"playlistend": 5}))
    calls = []

    def _pl_json(url, *a, **kw):
        calls.append(url)
        if "page=1" in url:
            return {
                "success": True,
                "data": {
                    "name": "Dance Mix",
                    "ownerUsername": "sbknight",
                    "videoDetails": [
                        {"_id": VID_A, "title": "Clip A", "duration": "0:45"},
                        {"_id": VID_B, "title": "Clip B", "durationSeconds": 60},
                    ],
                },
                "pagination": {"page": 1, "limit": 50, "total": 3, "totalPages": 2, "hasMore": True},
            }
        return {
            "success": True,
            "data": {
                "videoDetails": [
                    {"_id": VID_B, "title": "Clip B dup"},  # Cross-page overlap
                    {"_id": VID_C, "title": "Clip C", "durationSeconds": 90},
                ],
            },
            "pagination": {"page": 2, "limit": 50, "total": 3, "totalPages": 2, "hasMore": False},
        }

    ie._download_json = _pl_json
    pl = ie._real_extract(f"https://pmvhaven.com/playlists/{PLAYLIST_ID}")
    assert len(calls) == 2
    assert pl["extractor"] == "pmvhaven:playlist"
    assert pl["title"] == "Dance Mix"
    assert pl["uploader"] == "sbknight"
    assert [e["id"] for e in pl["entries"]] == [VID_A, VID_B, VID_C]
    assert all(e["ie_key"] == "PmvHaven" for e in pl["entries"])
    assert pl["entries"][0]["url"] == f"https://pmvhaven.com/video/clip-a_{VID_A}"
    assert worker._classify_kind(pl, len(pl["entries"])) == "playlist"

    # 2. User ID route resolves username then paginates and respects playlistend=2.
    ie_user = ea.PmvHavenCollectionIE()
    ie_user.set_downloader(_dummy_ydl({"playlistend": 2}))
    user_calls = []

    def _user_json(url, *a, **kw):
        user_calls.append(url)
        if f"/api/users/{USER_ID}" in url:
            return {"success": True, "data": {"username": "CheekyGooner"}}
        if "uploader=CheekyGooner&page=1" in url:
            return {
                "success": True,
                "videos": [
                    {"_id": VID_A, "title": "First"},
                    {"_id": VID_B, "title": "Second"},
                    {"_id": VID_C, "title": "Third"},
                ],
                "pagination": {"page": 1, "limit": 50, "total": 3, "totalPages": 1, "hasNext": False},
            }
        raise AssertionError(f"Unexpected URL: {url}")

    ie_user._download_json = _user_json
    prof = ie_user._real_extract(f"https://pmvhaven.com/users/{USER_ID}")
    assert len(user_calls) == 2
    assert prof["extractor"] == "pmvhaven:profile"
    assert prof["title"] == "CheekyGooner"
    assert [e["id"] for e in prof["entries"]] == [VID_A, VID_B]
    assert worker._classify_kind(prof, len(prof["entries"])) == "profile"

    # 3. Empty playlist / 404 profile errors.
    ie._download_json = lambda *a, **kw: {"success": True, "data": {"name": "Empty", "videoDetails": []}}
    with pytest.raises(ExtractorError, match="No public videos found"):
        ie._real_extract(f"https://pmvhaven.com/playlists/{PLAYLIST_ID}")

    def _raise_404(*a, **kw):
        raise _http_err(404, "HTTP Error 404")

    ie_user._download_json = _raise_404
    with pytest.raises(ExtractorError, match="HTTP 404"):
        ie_user._real_extract(f"https://pmvhaven.com/users/{USER_ID}")


def test_pmvhaven_registered_before_generic():
    fake_ydl = _dummy_ydl()
    fake_ydl._ies = {"Txxx": SimpleNamespace(ie_key=lambda: "Txxx"), "Generic": SimpleNamespace(ie_key=lambda: "Generic")}
    ea.register_engine_adapters(fake_ydl)
    keys = list(fake_ydl._ies.keys())
    assert "PmvHavenCollection" in keys and "PmvHaven" in keys
    assert keys.index("PmvHavenCollection") < keys.index("PmvHaven") < keys.index("Generic")
