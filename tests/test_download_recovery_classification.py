"""Canonical media error summaries must drive safe queue recovery, not guesses."""
import pytest

from bot.utils.media_registry import classify_media_error
from bot.workers.auto.transcode_retry import download_retry_scope, recovery_category


@pytest.mark.parametrize(("raw", "expected_media", "expected_recovery", "scope"), [
    ("Sign in to view this video", "cookie_required", "auth_or_policy", None),
    ("JavaScript challenge, verify you are human", "js_wall", "auth_or_policy", None),
    ("This video is unavailable in your region", "geo_blocked", "auth_or_policy", None),
    ("Too many requests", "rate_limited", "cdn_rate_limit", "host:cdn.example"),
    ("No space left on device", "disk_space", "disk_pressure", "job"),
    ("HTTP Error 404: Link not found", "expired_or_404", "permanent_source_gone", None),
    ("Link not found", "failed", "source_review", "job"),
    ("Download timed out", "timeout", "transient_network", "host:cdn.example"),
])
def test_canonical_media_summary_keeps_actionable_recovery(raw, expected_media, expected_recovery, scope):
    media = classify_media_error(raw)
    assert media["category"] == expected_media
    assert recovery_category(media["summary"], "DOWNLOAD") == expected_recovery
    assert download_retry_scope(media["summary"], 2, "cdn.example") == scope


@pytest.mark.parametrize(("reason", "kind", "expected", "scope"), [
    ("HTTP 429 quota exceeded", "DOWNLOAD", "cdn_rate_limit", "host:cdn.example"),
    ("Rate-limited by host", "DOWNLOAD", "cdn_rate_limit", "host:cdn.example"),
    ("Media host cooling down", "DOWNLOAD", "cdn_rate_limit", "host:cdn.example"),
    ("Disk quota exceeded", "DOWNLOAD", "disk_pressure", "job"),
    ("Filesystem quota exceeded", "DOWNLOAD", "disk_pressure", "job"),
    ("quota exceeded", "DISK_PRESSURE", "disk_pressure", "job"),
    ("storage quota exceeded", "DOWNLOAD", "disk_pressure", "job"),
    ("HTTP 404 at https://cdn.example/login?status=429&cookie=token", "DOWNLOAD",
     "permanent_source_gone", None),
])
def test_recovery_precedence_is_specific_to_host_or_disk(reason, kind, expected, scope):
    assert recovery_category(reason, kind) == expected
    assert download_retry_scope(reason, 2, "cdn.example") == scope
