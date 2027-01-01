"""Typed, sanitized source-access failure marker and diagnostic taxonomy helpers."""

from __future__ import annotations

from collections import Counter
from typing import Any
from urllib.parse import urlsplit

REPORTED_SOURCE_ACCESS_CATEGORIES = frozenset(
    {"cookie_required", "auth_required", "geo_blocked", "js_wall"}
)

LOGIN_ELIGIBLE_CATEGORIES = frozenset(
    {"cookie_required", "auth_required", "login_required", "private_content"}
)

NON_LOGIN_BLOCK_CATEGORIES = frozenset(
    {
        "geo_blocked",
        "paywall",
        "age_verification_required",
        "js_wall",
        "forbidden",
        "ssrf_blocked",
        "drm_protected",
        "cookie_config_error",
        "unsupported",
        "malformed_url",
        "extractor_no_formats",
        "tls_error",
        "expired_or_404",
        "live_stream",
        "height_cap",
        "non_video",
    }
)


class ReportedSourceAccessFailure(RuntimeError):
    """A public worker source-access denial already logged with a fixed category."""


def canonical_origin_from_record(record: dict[str, Any]) -> str:
    """Extract only scheme://host (never path/query/credentials) for non-secret failure grouping."""
    raw_origin = str(record.get("canonical_origin") or "").strip().lower()
    if raw_origin.startswith(("https://", "http://")):
        parsed = urlsplit(raw_origin)
        host = (parsed.hostname or "").lower().removeprefix("www.")
        if host:
            return f"{parsed.scheme.lower()}://{host}"
    try:
        variant = record["job_entry"][2]
        source = variant[4]
        if isinstance(source, (list, tuple)) and len(source) >= 2 and source[0] is True and isinstance(source[1], str):
            parsed = urlsplit(source[1].strip())
            scheme = parsed.scheme.lower()
            host = (parsed.hostname or "").lower().removeprefix("www.")
            if scheme in ("http", "https") and host:
                return f"{scheme}://{host}"
    except (KeyError, IndexError, TypeError, ValueError):
        pass
    return "unknown"


def group_failure_diagnostics(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Group failed-job records by (canonical_origin, category, extractor, ytdlp_version) without leaking URLs or secrets."""
    buckets: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    for rec in records or ():
        if not isinstance(rec, dict):
            continue
        origin = canonical_origin_from_record(rec)
        category = str(rec.get("error_category") or rec.get("recovery_category") or rec.get("category") or "unknown").strip().lower()
        extractor = str(rec.get("extractor") or "").strip()[:64] or "unknown"
        version = str(rec.get("ytdlp_version") or "").strip()[:32] or "unknown"
        key = (origin, category, extractor, version)
        bucket = buckets.get(key)
        if bucket is None:
            bucket = {
                "canonical_origin": origin,
                "category": category,
                "extractor": extractor,
                "ytdlp_version": version,
                "count": 0,
                "transient_count": 0,
                "retry_outcomes": Counter(),
            }
            buckets[key] = bucket
        bucket["count"] += 1
        if rec.get("is_transient"):
            bucket["transient_count"] += 1
        outcome = str(rec.get("retry_outcome") or "none").strip().lower()
        bucket["retry_outcomes"][outcome] += 1
    out = []
    for bucket in sorted(buckets.values(), key=lambda b: (-b["count"], b["canonical_origin"], b["category"])):
        out.append(
            {
                **bucket,
                "retry_outcomes": dict(bucket["retry_outcomes"]),
            }
        )
    return out
