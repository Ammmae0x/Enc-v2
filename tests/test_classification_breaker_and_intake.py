"""Regression tests for host_circuit_breaker typed 403 exemptions, media_registry classification, and intake evidence/HLS detection."""

from __future__ import annotations

from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import pytest

from bot.utils import host_circuit_breaker as hcb
from bot.utils import media_registry as mr
from bot.utils import public_http, ytdlp_utils
from bot.web import intake, intake_urls


@pytest.mark.parametrize(
    ("category", "evidence_code"),
    [
        ("paywall", "http_403_paywall"),
        ("age_verification_required", "http_403_age_verification"),
        ("session_expired", "http_403_session_expired"),
        ("signed_url_expired", "http_403_signed_url_expired"),
        ("", "http_403_nosuchkey"),
    ],
)
def test_host_breaker_exempts_typed_item_specific_403(category, evidence_code):
    exc = RuntimeError("HTTP Error 403: Forbidden")
    exc.status = 403
    exc.error_category = category
    exc.evidence_code = evidence_code
    assert hcb._failure(exc) is None


def test_host_breaker_still_trips_on_challenge_geo_or_generic_403():
    generic = RuntimeError("HTTP Error 403: Forbidden")
    generic.status = 403
    assert hcb._failure(generic) == "403"

    geo = RuntimeError("Geo-blocked — unavailable in your country")
    geo.status = 403
    geo.error_category = "geo_blocked"
    geo.evidence_code = "geo_blocked"
    assert hcb._failure(geo) == "403"

    challenge = RuntimeError("HTTP Error 403: Cloudflare challenge")
    challenge.status = 403
    challenge.error_category = "paywall"
    challenge.evidence_code = "http_403_paywall"
    assert hcb._failure(challenge) == "403"

    js_wall = RuntimeError("HTTP Error 403: Forbidden")
    js_wall.status = 403
    js_wall.error_category = "js_wall"
    js_wall.evidence_code = "http_403_challenge"
    assert hcb._failure(js_wall) == "403"


def test_media_registry_classifies_format_not_available_and_html_metadata():
    c1 = mr.classify_media_error(
        "ERROR: [generic] clip: Requested format is not available. Use --list-formats"
    )
    assert c1["category"] == "extractor_no_formats"
    c2 = mr.classify_media_error("Unable to extract metadata from HTML page")
    assert c2["category"] == "extractor_no_formats"


@pytest.mark.asyncio
@pytest.mark.parametrize("prefix", [b"#EXTM3U\n#EXT-X-VERSION:3\n", b"\xef\xbb\xbf#EXTM3U\n#EXTINF:5,\n"])
async def test_intake_detects_extensionless_extm3u_playlist(monkeypatch, prefix):
    monkeypatch.setattr(
        intake,
        "resolve_and_validate_public_http_url",
        AsyncMock(side_effect=lambda u, **kw: u),
    )

    class _FakeResp:
        status = 200
        headers = {"Content-Type": "text/plain; charset=utf-8"}

        class content:
            @staticmethod
            async def iter_chunked(_n):
                yield prefix

    @asynccontextmanager
    async def _fake_request(_method, _url, **_kw):
        yield _FakeResp()

    monkeypatch.setattr(public_http, "request", _fake_request)
    res = await intake.detect_url_intake_mode("https://cdn.example.test/stream/manifest")
    assert res["mode"] == "ytdlp"
    assert res["yt"] is True
    assert res["reason"] == "hls_magic"


@pytest.mark.asyncio
async def test_intake_urls_forwards_evidence_hint(monkeypatch):
    err = RuntimeError("failed")
    err.evidence_code = "redirect_same_site_home"
    err.http_status = None
    monkeypatch.setattr(
        intake,
        "resolve_and_validate_public_http_url",
        AsyncMock(side_effect=lambda u, **kw: u),
    )
    monkeypatch.setattr(ytdlp_utils, "validate", AsyncMock(side_effect=lambda u, q: (u, q or "best")))
    monkeypatch.setattr(ytdlp_utils, "looks_like_collection_url", lambda _u: True)
    monkeypatch.setattr(ytdlp_utils, "extract_collection", AsyncMock(side_effect=err))
    with pytest.raises(intake.APIError) as exc_info:
        await intake_urls.enqueue_direct_url(
            {"url": "https://www.example.test/playlist/1", "yt": True, "expand_collections": True},
            identity_fn=lambda _u: "id",
            save_fn=AsyncMock(return_value=True),
        )
    assert "home" in exc_info.value.message.lower()
