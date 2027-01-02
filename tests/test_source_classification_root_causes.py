"""Regression tests for PR 1: false login-required elimination, HTML scoping, Filester short-circuit, and circuit-breaker expiry isolation."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from bot.utils import (
    download_errors,
    engine_adapters as ea,
    filehost_extractors as fe,
    host_circuit_breaker as hcb,
    media_registry as mr,
)
from bot.workers.auto import transcode_retry as tr


@pytest.mark.parametrize(
    ("message", "detail", "http_status", "expected_cat", "expected_diag", "expected_login"),
    [
        # Anti-bot challenges mentioning "Sign in" or "--cookies" must NOT ask for owner cookies.
        (
            "Sign in to confirm you\u2019re not a bot. This helps protect our community. Use --cookies-from-browser or --cookies",
            "",
            None,
            "js_wall",
            "CAPTCHA_OR_ACCESS_POLICY_BLOCK",
            False,
        ),
        (
            "Sign in to confirm you're not a bot. Use --cookies-from-browser or --cookies",
            "",
            None,
            "js_wall",
            "CAPTCHA_OR_ACCESS_POLICY_BLOCK",
            False,
        ),
        # Video IDs / extractor prefixes containing auth words must not trigger cookie_required.
        (
            "yt-dlp failed to fetch media",
            "ERROR: [Example] my-login-tutorial-video: Unable to extract video data",
            None,
            "extractor_no_formats",
            "PUBLIC_METADATA_CHANGED",
            False,
        ),
        (
            "yt-dlp failed to fetch media",
            "ERROR: [Example] cookie-recipe-101: HTTP Error 403: Forbidden",
            403,
            "forbidden",
            "FORBIDDEN_UNCLASSIFIED",
            False,
        ),
        # Hedged generic login hints must not be treated as confirmed login requirements.
        (
            "This video may require login or cookies. Use --cookies",
            "",
            None,
            "failed",
            "UNCLASSIFIED",
            False,
        ),
        (
            "Redirection detected; the video may be deleted or require login",
            "",
            None,
            "failed",
            "UNCLASSIFIED",
            False,
        ),
        (
            "ERROR: [Example] abc: Failed to parse JSON (caused by JSONDecodeError)",
            "",
            None,
            "extractor_no_formats",
            "PUBLIC_METADATA_CHANGED",
            False,
        ),
        (
            "ERROR: [Example] abc: Unable to extract flashvars; please report this issue. Use --cookies",
            "",
            None,
            "extractor_no_formats",
            "PUBLIC_METADATA_CHANGED",
            False,
        ),
        # Truncated media containing byte count 403 must classify as corrupt_media, never forbidden.
        (
            "HTTP download truncated (403/1000 bytes)",
            "",
            None,
            "corrupt_media",
            "CORRUPT_MEDIA",
            False,
        ),
        # Expanded expired signed URL phrases on HTTP 403 remain distinct from confirmed 404/410.
        (
            "ERROR: [Example] abc: Access denied: invalid token or expired signature",
            "",
            403,
            "signed_url_expired",
            "SIGNED_URL_EXPIRED",
            False,
        ),
        (
            "HTTP Error 403: link has expired",
            "",
            403,
            "signed_url_expired",
            "SIGNED_URL_EXPIRED",
            False,
        ),
        # Explicit HTTP 401 must not be shadowed by generic "sign in" wording.
        (
            "ERROR: [Example] abc: HTTP Error 401: Unauthorized. Sign in required",
            "",
            401,
            "auth_required",
            "AUTH_REQUIRED_CONFIRMED",
            True,
        ),
        (
            "ERROR: [Example] abc: Your session has expired. Please log in again",
            "",
            401,
            "session_expired",
            "SESSION_EXPIRED",
            False,
        ),
        # Paywall phrases without literal "paywall".
        (
            "ERROR: [Example] abc: This video requires a subscription. Use --username and --password",
            "",
            None,
            "paywall",
            "DRM_PAYWALL_GEO_RESTRICTED",
            False,
        ),
        (
            "This content is only available to subscribers",
            "",
            None,
            "paywall",
            "DRM_PAYWALL_GEO_RESTRICTED",
            False,
        ),
        # Gofile private folder wording.
        (
            "Gofile content is private",
            "",
            None,
            "cookie_required",
            "AUTH_REQUIRED_CONFIRMED",
            True,
        ),
        # Explicit 403 with generic --cookies hint remains forbidden (not login-eligible).
        (
            "Unable to download webpage: HTTP Error 403: Forbidden. Use --cookies-from-browser or --cookies",
            "",
            403,
            "forbidden",
            "FORBIDDEN_UNCLASSIFIED",
            False,
        ),
        # Confirmed public-extractor auth challenges keep cookie_required.
        (
            "ERROR: [Example] abc: This video is only available for registered users. Use --cookies",
            "",
            None,
            "cookie_required",
            "AUTH_REQUIRED_CONFIRMED",
            True,
        ),
        (
            "HTTP Error 403",
            "Please sign in with cookies",
            None,
            "cookie_required",
            "AUTH_REQUIRED_CONFIRMED",
            True,
        ),
    ],
)
def test_classification_root_causes_and_canonical_taxonomy(
    message, detail, http_status, expected_cat, expected_diag, expected_login
):
    classified = mr.classify_media_error(message, detail, http_status=http_status)
    assert classified["category"] == expected_cat
    assert download_errors.canonical_diagnostic_code(classified["category"]) == expected_diag
    rec = {
        "reason": classified["summary"],
        "error_category": classified["category"],
        "err_type": "DOWNLOAD",
        "job_entry": ["clip.mp4", (1, None), ("v", "f", ("yt-dlp", "None"), None, (True, "https://example.test/v"))],
    }
    assert tr.is_login_eligible_for_auth_session(rec) is expected_login


def test_extract_ytdlp_extractor_id_sanitizes_output():
    assert mr.extract_ytdlp_extractor_id("ERROR: [Example:Playlist] abc123: Failed") == "example:playlist"
    assert mr.extract_ytdlp_extractor_id("[generic] item: Unsupported URL") == "generic"
    assert mr.extract_ytdlp_extractor_id("https://example.test/secret?token=1") == ""
    assert mr.extract_ytdlp_extractor_id("plain message without prefix") == ""


def test_looks_like_html_or_error_page_catches_json_fail_envelopes():
    assert mr.looks_like_html_or_error_page(b'{"status":"fail","code":"expired"}') is True
    assert mr.looks_like_html_or_error_page(b'{"status": 403, "detail": "denied"}') is True
    assert mr.looks_like_html_or_error_page(b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00") is False


def test_group_failure_diagnostics_includes_canonical_diagnostic_code():
    groups = download_errors.group_failure_diagnostics(
        [
            {
                "canonical_origin": "https://cdn.example.test",
                "error_category": "corrupt_media",
                "extractor": "direct",
                "ytdlp_version": "2026.12.12",
            }
        ]
    )
    assert len(groups) == 1
    assert groups[0]["diagnostic_code"] == "CORRUPT_MEDIA"
    assert groups[0]["category"] == "corrupt_media"


def test_check_login_or_paywall_ignores_script_template_and_comments():
    public_shell = (
        "<html><head><title>Public Video</title>"
        "<script>var i18n = {login: 'Please log in to watch', priv: 'this video is private'};</script>"
        "<style>/* sign in to watch this video */</style>"
        "</head><body>"
        "<!-- members-only video template -->"
        "<template><p>Sign in to watch this video</p></template>"
        "<noscript>Please log in to watch</noscript>"
        "<h1>Public Demo</h1></body></html>"
    )
    ea._check_login_or_paywall(public_shell, "public.example")

    real_wall = "<html><body><div><p>Sign in to watch this video</p></div></body></html>"
    with pytest.raises(ea.ExtractorError, match="requires login"):
        ea._check_login_or_paywall(real_wall, "gated.example")


def test_generic_fallback_eligible_ignores_auth_words_in_video_id_prefix():
    err = "ERROR: [Example] my-login-tutorial-123: No video formats found!"
    assert ea.is_generic_fallback_eligible(err) is True
    assert ea.is_generic_fallback_eligible("ERROR: [Example] abc: Sign in to view this video") is False


def test_circuit_breaker_does_not_trip_on_expired_signed_403_or_private_item():
    class _StatusErr(Exception):
        def __init__(self, msg: str, status: int):
            super().__init__(msg)
            self.status = status

    assert hcb._failure(_StatusErr("HTTP Error 403: Signature expired", 403)) is None
    assert hcb._failure(_StatusErr("HTTP Error 403: Access denied: invalid token expired", 403)) is None
    assert hcb._failure(_StatusErr("NoSuchKey", 403)) is None
    assert hcb._failure(_StatusErr("HTTP Error 403: Forbidden", 403)) == "403"
    assert hcb._failure(RuntimeError("Gofile content is private")) is None
    assert hcb._failure(RuntimeError("Link is password-protected")) is None
    assert hcb._failure(RuntimeError("Members only video")) is None


@pytest.mark.parametrize("status", [401, 403, 404, 410, 429])
def test_filester_short_circuits_on_access_missing_or_rate_limit_errors(status):
    ie = fe.FilesterIE()
    ie.set_downloader(
        SimpleNamespace(
            params={},
            cookiejar=None,
            Styles=SimpleNamespace(EMPHASIS=""),
            _format_err=lambda msg, *a, **kw: msg,
            report_warning=lambda *a, **kw: None,
            to_screen=lambda *a, **kw: None,
        )
    )
    ie._download_webpage = lambda *a, **kw: '<title>Clip.mp4 | filester.si</title>'
    calls: list[str] = []

    def _fake_json(url, vid, note="", **kw):
        calls.append(url)
        err = fe.ExtractorError(f"HTTP Error {status}", expected=True)
        err.status = status
        raise err

    ie._download_json = _fake_json
    with pytest.raises(fe.ExtractorError, match=str(status)):
        ie._real_extract("https://filester.si/d/TestSlug1")
    assert calls == ["https://filester.si/v2/api/public/download"]
