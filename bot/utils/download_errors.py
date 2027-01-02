"""Typed, sanitized source-access failure marker and diagnostic taxonomy helpers."""

from __future__ import annotations

from collections import Counter
import hashlib
import math
import re
import secrets
from typing import Any
from urllib.parse import urlsplit

_PROCESS_ORIGIN_SALT = secrets.token_bytes(16)
_SAFE_ENUM_RE = re.compile(r"[^a-z0-9:._-]+")
_ALLOWED_STAGES = frozenset(
    {
        "preflight",
        "resolve",
        "download",
        "merge",
        "verify",
        "backoff",
        "complete",
        "cooldown_defer",
    }
)
_ALLOWED_PHASES = frozenset(
    {
        "preflight",
        "page_fetch",
        "redirect_check",
        "metadata_missing",
        "json_layout",
        "no_formats",
        "format_select",
        "media_probe",
        "media_transfer",
        "manifest_fetch",
        "merge",
        "verify",
    }
)
_SAFE_EXC_CLASS_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,63}$", re.ASCII)
_ALLOWED_RETRY_DECISIONS = frozenset(
    {
        "none",
        "token_retry",
        "stall_retry",
        "retry_job",
        "retry_host",
        "retry_dc",
        "defer_cooldown",
        "defer_anomaly_brake",
        "park_source_review",
        "park_permanent_gone",
        "park_auth_policy",
        "park_session_expired",
        "park_unretryable",
        "terminal_candidate",
    }
)


def _clean_enum(value: Any, *, max_len: int = 48) -> str:
    text = str(value or "").strip().lower()
    if not text or any(tok in text for tok in ("://", "?", "&", "/", "@", "=", ";")):
        return ""
    return _SAFE_ENUM_RE.sub("_", text).strip("_")[:max_len]


def clean_http_status(value: Any) -> int | None:
    """Return validated nullable HTTP status (100..599); never guess from error text."""
    return value if type(value) is int and 100 <= value <= 599 else None


# Fixed, non-secret observations that warrant owner review, not another
# unchanged download request. Shared by error reporting and retry policy.
SOURCE_REVIEW_TERMINAL_EVIDENCE = frozenset({
    "redirect_missing_target", "redirect_same_site_home", "redirect_missing_video_id",
    "redirect_wrong_video_identity", "redirect_foreign_origin", "redirect_unqualified_target",
    "redirect_noncanonical_route", "metadata_identity_mismatch", "source_removed_notice",
    "metadata_missing", "json_layout_changed", "extractor_no_formats",
})


def is_explicit_source_review_evidence(evidence_code, http_status=None) -> bool:
    return (clean_http_status(http_status) is None
            and str(evidence_code or "").strip().lower() in SOURCE_REVIEW_TERMINAL_EVIDENCE)


_LEGACY_GONE_SUMMARY = "link expired, deleted, or not found (404/410)."
_ORIGIN_ID_RE = re.compile(r"origin:(?:[0-9a-f]{12}|unknown)", re.ASCII)


def is_authorized_source_record(record: dict[str, Any]) -> bool:
    """Keep malformed/restored auth markers and already-masked records private."""
    from bot.utils.source_session_manager import is_queue_meta_auth_required

    return (
        is_queue_meta_auth_required(record.get("queue_meta"))
        or str(record.get("canonical_origin") or "").strip().lower() == "authorized-source"
    )


def legacy_unconfirmed_gone(record: dict[str, Any]) -> bool:
    """Identify the exact obsolete generated summary, never a genuine HTTP response.

    These rows remain parked for owner review; no retry, auth grant or queue change.
    A confirmed HTTP status/evidence or an authorization marker takes precedence.
    """
    if str(record.get("err_type") or "").upper() != "DOWNLOAD":
        return False
    if is_authorized_source_record(record):
        return False
    if clean_http_status(record.get("http_status")) is not None:
        return False
    evidence = str(record.get("evidence_code") or "").strip().lower()
    if evidence not in ("", "legacy_summary_unconfirmed"):
        return False
    category = str(record.get("error_category") or "").strip().lower()
    if category not in ("", "expired_or_404", "source_review"):
        return False
    reason = " ".join(str(record.get("reason") or "").casefold().split())
    reason = reason.removeprefix("runtimeerror: ").removeprefix("valueerror: ")
    return reason == _LEGACY_GONE_SUMMARY


def safe_origin_id(value: Any, origin: str) -> str:
    """Accept only the generated identifier shape, not arbitrary backup text."""
    text = str(value or "").strip()
    return text if _ORIGIN_ID_RE.fullmatch(text) else opaque_origin_id(origin)


def sanitize_stage(value: Any) -> str:
    text = str(value or "").strip().lower()
    return text if text in _ALLOWED_STAGES else ""


def sanitize_phase(value: Any) -> str:
    text = str(value or "").strip().lower()
    return text if text in _ALLOWED_PHASES else ""


def sanitize_exc_class(value: Any) -> str:
    text = str(value or "").strip()
    if not text or not _SAFE_EXC_CLASS_RE.fullmatch(text):
        return ""
    return text


def sanitize_retry_decision(value: Any) -> str:
    text = str(value or "").strip().lower()
    return text if text in _ALLOWED_RETRY_DECISIONS else ""


def sanitize_elapsed_ms(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    # JSON integers can exceed the floating-point range. Clamp before
    # conversion so optional diagnostic data cannot abort failure recovery.
    if isinstance(value, int):
        if value < 0:
            return None
        value = min(value, 86_400_000)
    val = float(value)
    if not math.isfinite(val) or val < 0.0:
        return None
    return round(min(86_400_000.0, val), 1)


def opaque_origin_id(raw_origin_or_url: str) -> str:
    """Return a privacy-safe process-salted opaque origin identifier (`origin:<12hex>`)."""
    text = str(raw_origin_or_url or "").strip().lower()
    if not text:
        return "origin:unknown"
    canonical = text
    if "://" in text:
        try:
            parsed = urlsplit(text)
            host = (parsed.hostname or "").lower().removeprefix("www.")
            canonical = f"{parsed.scheme.lower()}://{host}" if host else ""
        except ValueError:
            canonical = ""
    else:
        canonical = text.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0].removeprefix("www.")
    if not canonical:
        return "origin:unknown"
    digest = hashlib.sha256(_PROCESS_ORIGIN_SALT + canonical.encode("utf-8", errors="ignore")).hexdigest()
    return f"origin:{digest[:12]}"


def build_diagnostic_record(
    *,
    error_category: str = "failed",
    evidence_code: str = "",
    http_status: int | None = None,
    extractor: str = "",
    origin: str = "",
    authorized_mode: bool = False,
    stage: str = "",
    phase: str = "",
    exc_class: str = "",
    retry_decision: str = "none",
    elapsed_ms: float | None = None,
    ytdlp_version: str = "",
) -> dict[str, Any]:
    """Build bounded diagnostic evidence separating classification from confirmed HTTP evidence."""
    cat = _clean_enum(error_category) or "failed"
    ev = _clean_enum(evidence_code) or "unclassified"
    status = clean_http_status(http_status)
    out: dict[str, Any] = {
        "classification": {
            "error_category": cat,
            "diagnostic_code": canonical_diagnostic_code(cat),
        },
        "evidence": {
            "http_status": status,
            "evidence_code": ev,
            "stage": sanitize_stage(stage),
            "retry_decision": sanitize_retry_decision(retry_decision) or "none",
        },
        "origin_id": opaque_origin_id(origin),
    }
    if not authorized_mode:
        clean_ext = _clean_enum(extractor)
        if clean_ext:
            out["evidence"]["extractor"] = clean_ext
        clean_phase = sanitize_phase(phase)
        if clean_phase:
            out["evidence"]["phase"] = clean_phase
        clean_exc = sanitize_exc_class(exc_class)
        if clean_exc:
            out["evidence"]["exc_class"] = clean_exc
        pub_origin = canonical_origin_from_record({"canonical_origin": origin}) if origin else "unknown"
        if pub_origin != "unknown":
            out["canonical_origin"] = pub_origin
    else:
        out["canonical_origin"] = "authorized-source"
    ms = sanitize_elapsed_ms(elapsed_ms)
    if ms is not None:
        out["evidence"]["elapsed_ms"] = ms
    ver = str(ytdlp_version or "").strip()
    if ver and "://" not in ver and "?" not in ver:
        out["evidence"]["ytdlp_version"] = ver[:32]
    return out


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
        "signed_url_expired",
        "live_stream",
        "height_cap",
        "non_video",
        "corrupt_media",
    }
)

CANONICAL_DIAGNOSTIC_MAP: dict[str, str] = {
    "public_ok": "PUBLIC_OK",
    "ok": "PUBLIC_OK",
    "unsupported": "UNSUPPORTED_EXTRACTOR",
    "malformed_url": "UNSUPPORTED_EXTRACTOR",
    "live_stream": "UNSUPPORTED_EXTRACTOR",
    "extractor_no_formats": "PUBLIC_METADATA_CHANGED",
    "public_metadata_changed": "PUBLIC_METADATA_CHANGED",
    "cookie_config_error": "PUBLIC_METADATA_CHANGED",
    "expired_or_404": "MISSING_OR_EXPIRED_MEDIA",
    "signed_url_expired": "SIGNED_URL_EXPIRED",
    "timeout": "TRANSIENT_NETWORK",
    "transient_network": "TRANSIENT_NETWORK",
    "upstream_5xx": "TRANSIENT_NETWORK",
    "network": "TRANSIENT_NETWORK",
    "tls_error": "TRANSIENT_NETWORK",
    "rate_limited": "RATE_LIMITED",
    "cdn_rate_limit": "RATE_LIMITED",
    "forbidden": "FORBIDDEN_UNCLASSIFIED",
    "unauthorized_source": "FORBIDDEN_UNCLASSIFIED",
    "cookie_required": "AUTH_REQUIRED_CONFIRMED",
    "auth_required": "AUTH_REQUIRED_CONFIRMED",
    "login_required": "AUTH_REQUIRED_CONFIRMED",
    "private_content": "AUTH_REQUIRED_CONFIRMED",
    "session_expired": "SESSION_EXPIRED",
    "session_revoked": "SESSION_EXPIRED",
    "js_wall": "CAPTCHA_OR_ACCESS_POLICY_BLOCK",
    "ssrf_blocked": "CAPTCHA_OR_ACCESS_POLICY_BLOCK",
    "age_verification_required": "CAPTCHA_OR_ACCESS_POLICY_BLOCK",
    "drm_protected": "DRM_PAYWALL_GEO_RESTRICTED",
    "paywall": "DRM_PAYWALL_GEO_RESTRICTED",
    "geo_blocked": "DRM_PAYWALL_GEO_RESTRICTED",
    "corrupt_media": "CORRUPT_MEDIA",
    "non_video": "CORRUPT_MEDIA",
    "empty_body": "CORRUPT_MEDIA",
    "failed": "UNCLASSIFIED",
    "unclassified": "UNCLASSIFIED",
    "source_review": "UNCLASSIFIED",
}
_CANONICAL_CODES = frozenset(CANONICAL_DIAGNOSTIC_MAP.values())


def canonical_diagnostic_code(category: str | None) -> str:
    """Project internal error_category values onto the Stage 2 diagnostic taxonomy."""
    key = str(category or "").strip().lower()
    if key in CANONICAL_DIAGNOSTIC_MAP:
        return CANONICAL_DIAGNOSTIC_MAP[key]
    upper = key.upper()
    return upper if upper in _CANONICAL_CODES else "UNCLASSIFIED"


class ReportedSourceAccessFailure(RuntimeError):
    """A public worker source-access denial already logged with a fixed category."""


class ReportedSourceReviewFailure(RuntimeError):
    """A definite public-source review observation already logged with fixed evidence."""


def canonical_origin_from_record(record: dict[str, Any]) -> str:
    """Extract only scheme://host (never path/query/credentials) for non-secret failure grouping.

    Authorized-session records return `"authorized-source"` so protected origins are never exposed.
    """
    if is_authorized_source_record(record):
        return "authorized-source"
    raw_origin = str(record.get("canonical_origin") or "").strip().lower()
    if raw_origin == "authorized-source":
        return "authorized-source"

    def public_origin(value):
        try:
            parsed = urlsplit(value)
            scheme = parsed.scheme.lower()
            host = (parsed.hostname or "").lower().removeprefix("www.")
            if scheme not in ("http", "https") or not re.fullmatch(r"[a-z0-9.:-]+", host, re.ASCII):
                return None
            if ":" in host:
                host = f"[{host}]"
            return f"{scheme}://{host}"
        except ValueError:
            return None

    if raw_origin.startswith(("https://", "http://")):
        origin = public_origin(raw_origin)
        if origin:
            return origin
    try:
        source = record["job_entry"][2][4]
        if isinstance(source, (list, tuple)) and len(source) >= 2 and source[0] is True and isinstance(source[1], str):
            origin = public_origin(source[1].strip())
            if origin:
                return origin
    except (KeyError, IndexError, TypeError):
        pass
    return "unknown"


def group_failure_diagnostics(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Group failed-job records by (canonical_origin, category, extractor, ytdlp_version) without leaking URLs or secrets."""
    buckets: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    for rec in records or ():
        if not isinstance(rec, dict):
            continue
        origin = canonical_origin_from_record(rec)
        legacy_review = legacy_unconfirmed_gone(rec)
        category = (
            "source_review" if legacy_review else
            (_clean_enum(rec.get("error_category") or rec.get("recovery_category") or rec.get("category")) or "unknown")
        )
        extractor = "" if origin == "authorized-source" else (_clean_enum(rec.get("extractor"), max_len=64) or "unknown")
        if origin == "authorized-source":
            extractor = "authorized"
        version = str(rec.get("ytdlp_version") or "").strip()[:32] or "unknown"
        key = (origin, category, extractor, version)
        bucket = buckets.get(key)
        if bucket is None:
            bucket = {
                "canonical_origin": origin,
                "origin_id": safe_origin_id(rec.get("origin_id"), origin),
                "category": category,
                "diagnostic_code": canonical_diagnostic_code(category),
                "extractor": extractor,
                "ytdlp_version": version,
                "count": 0,
                "transient_count": 0,
                "retry_outcomes": Counter(),
                "http_status_counts": Counter(),
                "evidence_codes": Counter(),
                "stages": Counter(),
                "phases": Counter(),
                "exc_classes": Counter(),
                "retry_decisions": Counter(),
            }
            buckets[key] = bucket
        bucket["count"] += 1
        if rec.get("is_transient"):
            bucket["transient_count"] += 1
        outcome = str(rec.get("retry_outcome") or "none").strip().lower()
        bucket["retry_outcomes"][outcome] += 1
        status = clean_http_status(rec.get("http_status"))
        bucket["http_status_counts"][str(status) if status is not None else "none"] += 1
        ev = "legacy_summary_unconfirmed" if legacy_review else _clean_enum(rec.get("evidence_code"))
        if ev:
            bucket["evidence_codes"][ev] += 1
        st = sanitize_stage(rec.get("stage"))
        if st:
            bucket["stages"][st] += 1
        if origin != "authorized-source":
            ph = sanitize_phase(rec.get("phase"))
            if ph:
                bucket["phases"][ph] += 1
            ec = sanitize_exc_class(rec.get("exc_class"))
            if ec:
                bucket["exc_classes"][ec] += 1
        rd = sanitize_retry_decision(rec.get("retry_decision"))
        if rd:
            bucket["retry_decisions"][rd] += 1
    out = []
    for bucket in sorted(buckets.values(), key=lambda b: (-b["count"], b["canonical_origin"], b["category"])):
        out.append(
            {
                **bucket,
                "retry_outcomes": dict(bucket["retry_outcomes"]),
                "http_status_counts": dict(bucket["http_status_counts"]),
                "evidence_codes": dict(bucket["evidence_codes"]),
                "stages": dict(bucket["stages"]),
                "phases": dict(bucket["phases"]),
                "exc_classes": dict(bucket["exc_classes"]),
                "retry_decisions": dict(bucket["retry_decisions"]),
            }
        )
    return out
