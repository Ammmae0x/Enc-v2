from __future__ import annotations

import math
import re
from contextlib import asynccontextmanager
from contextvars import ContextVar
from typing import Any
from urllib.parse import urlsplit

from bot.utils.download_errors import is_explicit_source_review_evidence as _explicit_source_review_evidence
from bot.utils.file_io import file_io


def classify_failure_category(reason: str, err_type: str = "") -> tuple[str, bool]:
    """Classify a failed job into `(category, is_transient)` for smart `/failed` retry/cleanup."""
    et = str(err_type or "").strip().upper()
    low = str(reason or "").strip().lower()

    if et == "STALL" or any(
        k in low for k in ("stall", "watchdog", "hung", "no progress")
    ):
        return "STALL", True
    if et in ("OOM", "OOM_KILLED") or any(
        k in low
        for k in (
            "oom",
            "out of memory",
            "cannot allocate memory",
            "sigkill",
            "exit code -9",
            "code -9",
            "code 137",
            "oom-kill",
            "was killed",
            "killed by signal",
        )
    ):
        return "OOM", True
    if et in ("INPUT_INVALID", "OUTPUT_INVALID", "DECODER_ERROR", "BLOAT_GUARD") or any(
        k in low
        for k in (
            "moov atom not found",
            "invalid data found",
            "corrupt",
            "duration 0",
            "output validation failed",
            "input validation failed",
            "bloat",
            "truncated",
        )
    ):
        return "CORRUPT_MEDIA", False
    if any(
        k in low
        for k in (
            "file too large",
            "file_parts_invalid",
            "media_invalid",
            "chat_write_forbidden",
            "upload rejected",
            "entity_too_large",
            "400 bad request",
        )
    ) or re.search(
        r"\b(?:http(?:/\d(?:\.\d)?)?\s*|status\s*[:=]?\s*)413\b|\b413\s+(?:payload|request\s+entity)\b",
        low,
    ) or (et == "UPLOAD" and re.search(r"\b413\b", low)):
        return "UPLOAD_REJECTED", False
    if et == "DOWNLOAD" and any(
        k in low
        for k in (
            "unsupported url",
            "no playable extractor",
            "malformed or invalid url",
            "invalid url",
            "live streams are not supported",
            "quality cap",
            "height cap",
            "drm-protected",
            "drm protected",
            "tls/ssl certificate verification failed",
            "certificate verify failed",
            "no playable video formats",
            "local cookie configuration",
            "non-video",
            "did not return a playable",
            "too many redirects",
        )
    ):
        return "PERMANENT_DOWNLOAD", False
    if et == "UPLOAD" and re.search(r"\b(?:http(?:/\d(?:\.\d)?)?\s*|status\s*[:=]?\s*)(?:400|405|422)\b", low):
        return "UPLOAD_REJECTED", False
    if et in ("ENCODER_ERROR", "FILTER_ERROR", "MUX_ERROR") or any(
        k in low
        for k in (
            "unknown encoder",
            "encoder not found",
            "unrecognized option",
            "invalid argument",
            "filtergraph",
            "invalid filter",
            "option not found",
            "pixel format",
            "could not find tag",
        )
    ):
        return "CODEC_CONFIG", False
    if et in ("TRANSIENT_NET",) or any(
        k in low
        for k in (
            "timeout",
            "timed out",
            "floodwait",
            "connection reset",
            "connectionerror",
            "file_reference_expired",
            "broken pipe",
            "temporarily",
            "network",
            "disconnect",
            "502",
            "503",
            "504",
            "rate limit",
            "rate-limited",
            "too many requests",
            "cooling down",
        )
    ):
        return "TRANSIENT_NET", True
    if et in ("DOWNLOAD", "UPLOAD"):
        return "DOWNLOAD_ERROR", False
    return "CODEC_CONFIG", False


RECOVERY_ACTIONS = {
    "transient_network": "Retry with backoff after the source is reachable.",
    "cdn_rate_limit": "Wait for the host cooldown before retrying.",
    "ffmpeg_stream_compat": "Review the selected tracks, output container and preset.",
    "subtitle_mux_error": "Check the subtitle codec or choose a compatible container.",
    "disk_pressure": "Reclaim disk space before retrying.",
    "permanent_source_gone": "Replace the missing or corrupt source before replaying.",
    "auth_or_policy": "Check source authorization or intake policy before replaying.",
    "session_expired": "Renew the authorized session or provide a public link before replaying.",
    "source_review": "Review source metadata, extractor compatibility, or link validity before replaying.",
}
# Require an HTTP status context so byte counts like "(403/1000 bytes)" or "(404/410)" never trigger false status rules.
_HTTP_CODE = re.compile(
    r"\b(?:http(?:/\d(?:\.\d)?)?\s*(?:error\s*)?|status\s*[:=]?\s*|code\s*[:=]?\s*|error\s*[:=]?\s*)"
    r"(401|403|404|410|429|502|503|504)\b(?!\s*/\s*(?:\d+\s*bytes?|410\b))"
)
_CONFIRMED_GONE_EVIDENCE = frozenset(
    {
        "http_404",
        "http_410",
        "http_404_text",
        "http_410_text",
        "http_403_nosuchkey",
        "http_403_nosuchkey_text",
    }
)


def _clean_http_status(value: Any) -> int | None:
    return value if type(value) is int and 100 <= value <= 599 else None


def recovery_category(
    reason,
    err_type="",
    *,
    error_category: str | None = None,
    http_status: int | None = None,
    evidence_code: str | None = None,
):
    """Project actionable categories independently of the legacy /failed taxonomy.

    Structured `http_status`, `error_category`, and `evidence_code` take precedence over
    sanitized text so ambiguous wording or summary strings never fabricate HTTP 404/410.
    """
    detail = str(reason or "")[:2048].lower()
    # URLs may contain untrusted paths, statuses or credentials. Only inspect
    # the error text around them and never publish it in the playbook.
    detail = re.sub(r"https?://[^\s<>]+", "", detail)
    status = _HTTP_CODE.search(detail)
    code = status[1] if status else ""
    kind = str(err_type or "").upper()
    clean_status = _clean_http_status(http_status)
    explicit_cat = str(error_category or "").strip().lower()
    explicit_ev = str(evidence_code or "").strip().lower()
    legacy, _ = classify_failure_category(detail, kind)
    if kind == "DISK_PRESSURE" or explicit_cat == "disk_space" or any(x in detail for x in (
        "no space left", "insufficient disk", "disk full", "disk pressure", "enospc",
        "disk quota", "filesystem quota", "storage quota",
    )):
        return "disk_pressure"

    if kind in ("", "DOWNLOAD"):
        # A stale broad/generic retry classification must never override an
        # actual typed authorization refusal. Specific verified classifications
        # (session expiry, signed reference expiry, NoSuchKey) remain below.
        if clean_status in (401, 403) and explicit_cat in (
            "", "failed", "unclassified", "source_review", "timeout", "upstream_5xx", "rate_limited",
        ):
            return "auth_or_policy"
        if _explicit_source_review_evidence(explicit_ev, clean_status) and explicit_cat in (
            "", "failed", "unclassified", "source_review", "timeout", "upstream_5xx", "extractor_no_formats",
        ):
            return "source_review"
        if explicit_cat == "session_expired":
            return "session_expired"
        if explicit_cat == "signed_url_expired":
            return "source_review"
        if explicit_cat == "extractor_no_formats":
            return "source_review"
        if explicit_cat in (
            "auth_required",
            "cookie_required",
            "forbidden",
            "js_wall",
            "geo_blocked",
            "paywall",
            "age_verification_required",
            "drm_protected",
            "ssrf_blocked",
        ):
            return "auth_or_policy"
        if explicit_cat == "rate_limited":
            return "cdn_rate_limit"
        if explicit_cat in ("timeout", "upstream_5xx"):
            return "transient_network"
        if explicit_cat == "expired_or_404":
            if clean_status in (404, 410) or explicit_ev in _CONFIRMED_GONE_EVIDENCE:
                return "permanent_source_gone"
            return "source_review"
        if explicit_cat in (
            "unsupported",
            "malformed_url",
            "live_stream",
            "height_cap",
            "cookie_config_error",
            "tls_error",
            "non_video",
            "corrupt_media",
        ):
            return "permanent_source_gone"
        if explicit_cat in ("failed", "unclassified", "source_review"):
            return "source_review"
        if clean_status in (404, 410):
            return "permanent_source_gone"
        if clean_status == 401:
            return "auth_or_policy"
        if clean_status == 403:
            return "auth_or_policy"
        if clean_status in (429, 503):
            return "cdn_rate_limit"
        if clean_status is not None and 500 <= clean_status <= 599:
            return "transient_network"

    if code in ("401", "403") or any(x in detail for x in (
        "unauthorized", "forbidden", "datacenter ip policy", "intake policy", "access policy", "source policy",
        "blocked by policy", "private address", "ssrf", "blocked host",
        # Exact sanitized media_registry summaries for login, challenge,
        # and region-restricted sources; none is a transient download fault.
        "cookie, login, or password required", "protected by a javascript/anti-bot challenge",
        "geo-blocked — this video is unavailable", "drm-protected media",
        "paywall restriction", "age-verification restriction",
    )):
        return "auth_or_policy"
    if "signed media url expired" in detail:
        return "source_review"
    if "session or auth token expired" in detail or "session expired" in detail:
        return "session_expired"
    if "no playable video formats" in detail or "unclassified download failure" in detail:
        return "source_review"
    if code in ("404", "410") or kind in ("SOURCE_GONE", "INPUT_INVALID", "DECODER_ERROR") or (
        legacy == "PERMANENT_DOWNLOAD" and "no playable video formats" not in detail
    ) or (
        legacy == "CORRUPT_MEDIA" and kind not in ("OUTPUT_INVALID", "BLOAT_GUARD")
    ) or any(x in detail for x in (
        "file not found", "source missing", "non-video",
        "did not return a playable", "unsupported url", "malformed or invalid url",
        "live streams are not supported", "local cookie configuration",
        "object key missing (http 403 nosuchkey)",
        "source returned http 404", "source returned http 410",
        "source reported http 404", "source reported http 410",
    )):
        return "permanent_source_gone"
    if code == "429" or any(x in detail for x in (
        "rate limit", "rate-limited", "too many requests", "cooling down", "quota exceeded by host",
    )):
        return "cdn_rate_limit"
    # The media_registry rate-limit summary also says quota exceeded, so
    # preserve generic disk quota recovery only after checking the host.
    if "quota exceeded" in detail:
        return "disk_pressure"
    if kind == "SUBTITLE_MUX_ERROR" or (
        any(x in detail for x in ("subtitle", "mov_text", "subrip", "pgs"))
        and any(x in detail for x in ("mux", "incompatible", "unsupported", "invalid", "header", "codec"))
    ):
        return "subtitle_mux_error"
    if legacy == "TRANSIENT_NET" or code in ("502", "503", "504") or any(
        x in detail for x in (
            "dns", "connection refused", "connection closed", "host unreachable",
            # The sanitized summary includes "stalled", which the legacy
            # taxonomy catches as STALL before its network cases.
            "download timed out or connection stalled",
        )
    ):
        return "transient_network"
    if kind == "DOWNLOAD":
        return "source_review"
    return "ffmpeg_stream_compat"


_NON_RETRYABLE_RECOVERY = ("permanent_source_gone", "auth_or_policy")
_REVIEW_RECOVERY = ("source_review", "session_expired")
_RETRYABLE_DOWNLOAD_RECOVERY = ("transient_network", "cdn_rate_limit", "disk_pressure")


# Canonical bounded messages generated by the source downloader, not generic
# HTTP status numbers from Telegram or arbitrary URLs/filenames.
_SOURCE_ACCESS_PREFIXES = (
    "cookie, login, or password required",
    "protected by a javascript/anti-bot challenge",
    "geo-blocked — this video is unavailable",
    "blocked by ssrf safety guard",
    "authentication required (http 401) — valid credentials or a public link",
    "access forbidden (http 403) — blocked by host",
    "paywall restriction",
    "age-verification restriction",
)

_LOGIN_ELIGIBLE_PREFIXES = (
    "cookie, login, or password required",
    "authentication required (http 401) — valid credentials or a public link",
)


def _canonical_source_access_reason(reason):
    detail = " ".join(str(reason or "")[:2048].casefold().split())
    for prefix in ("runtimeerror: ", "valueerror: "):
        detail = detail.removeprefix(prefix)
    return detail.startswith(_SOURCE_ACCESS_PREFIXES)


def is_login_eligible_for_auth_session(record) -> bool:
    """Return True only for genuine account/login/cookie/401 failures, never policy restrictions."""
    if not isinstance(record, dict):
        return False
    from bot.utils.download_errors import LOGIN_ELIGIBLE_CATEGORIES, NON_LOGIN_BLOCK_CATEGORIES

    from bot.utils.media_registry import classify_media_error

    err_cat = str(record.get("error_category") or "").strip().lower()
    status = _clean_http_status(record.get("http_status"))
    # A stale saved login classification is not permission to attach credentials
    # when stronger structured evidence identifies a non-authentication failure.
    if (status is not None and status >= 400 and status != 401
            or _explicit_source_review_evidence(record.get("evidence_code"), status)):
        return False
    detail = " ".join(str(record.get("reason") or "")[:2048].casefold().split())
    for prefix in ("runtimeerror: ", "valueerror: "):
        detail = detail.removeprefix(prefix)
    if detail in ("session_expired", "session_revoked"):
        from bot.utils.source_session_manager import is_queue_meta_auth_required

        return (err_cat not in NON_LOGIN_BLOCK_CATEGORIES - {"expired_or_404"}
                and is_queue_meta_auth_required(record.get("queue_meta")))
    classified = classify_media_error(
        str(record.get("reason") or ""),
        http_status=status,
    )
    if classified.get("category") in NON_LOGIN_BLOCK_CATEGORIES:
        return False
    if err_cat in NON_LOGIN_BLOCK_CATEGORIES:
        return False
    if err_cat in LOGIN_ELIGIBLE_CATEGORIES:
        return True
    if detail.startswith(_LOGIN_ELIGIBLE_PREFIXES):
        return True
    return detail in ("authorization_required", "auth_blocked")


def is_source_access_blocked(record):
    """Block unchanged source replays; never infer site auth from generic Telegram 403."""
    if not isinstance(record, dict):
        return False
    from bot.utils.source_session_manager import AUTH_FAILURE_CODES, is_queue_meta_auth_required

    if is_queue_meta_auth_required(record.get("queue_meta")):
        return True
    reason = record.get("reason")
    if _canonical_source_access_reason(reason):
        return True
    if str(record.get("err_type") or "").upper() != "DOWNLOAD":
        return False
    if str(reason or "").strip().lower() in AUTH_FAILURE_CODES:
        return True
    try:
        variant = record["job_entry"][2]
        source, backend = variant[4], variant[2][0]
        if (not isinstance(source, (list, tuple)) or len(source) < 2 or source[0] is not True
                or not isinstance(backend, str) or backend.strip().lower() in ("", "tg", "telegram")
                or not isinstance(source[1], str)):
            return False
        url = urlsplit(source[1])
        if url.scheme.lower() not in ("http", "https") or not url.hostname:
            return False
    except (KeyError, IndexError, TypeError, ValueError):
        return False
    return (
        recovery_category(
            reason,
            "DOWNLOAD",
            error_category=record.get("error_category"),
            http_status=record.get("http_status"),
            evidence_code=record.get("evidence_code"),
        )
        == "auth_or_policy"
    )


def failure_playbook(record):
    if is_source_access_blocked(record):
        return {"recovery_category": "auth_or_policy", "recovery_action": RECOVERY_ACTIONS["auth_or_policy"]}
    from bot.utils.download_errors import legacy_unconfirmed_gone

    if legacy_unconfirmed_gone(record):
        return {"recovery_category": "source_review", "recovery_action": RECOVERY_ACTIONS["source_review"]}
    category = record.get("recovery_category")
    if not isinstance(category, str) or category not in RECOVERY_ACTIONS:
        category = recovery_category(
            record.get("reason"),
            record.get("err_type"),
            error_category=record.get("error_category"),
            http_status=record.get("http_status"),
            evidence_code=record.get("evidence_code"),
        )
    if str(record.get("err_type") or "").upper() == "DOWNLOAD":
        # Prior deployments persisted the old classification. Re-evaluate
        # known sanitized reasons without the generic DOWNLOAD fallback;
        # never promote an already-blocked source based on a stale retry flag.
        observed = recovery_category(
            record.get("reason"),
            "DOWNLOAD",
            error_category=record.get("error_category"),
            http_status=record.get("http_status"),
            evidence_code=record.get("evidence_code"),
        )
        if observed in _NON_RETRYABLE_RECOVERY or (
            category not in _NON_RETRYABLE_RECOVERY
            and observed in (*_RETRYABLE_DOWNLOAD_RECOVERY, *_REVIEW_RECOVERY)
        ):
            if (observed != "source_review" or category in ("permanent_source_gone", "ffmpeg_stream_compat")
                    or _explicit_source_review_evidence(record.get("evidence_code"), record.get("http_status"))):
                category = observed
    return {"recovery_category": category, "recovery_action": RECOVERY_ACTIONS[category]}


def can_quick_codec_retry(record):
    """Codec-only retry controls cannot repair blocked, missing, review, network, rate-limit, or disk failures."""
    return failure_playbook(record)["recovery_category"] not in (
        *_NON_RETRYABLE_RECOVERY,
        *_REVIEW_RECOVERY,
        *_RETRYABLE_DOWNLOAD_RECOVERY,
    )


def _failed_record_category(record, fallback):
    """Normalize only proven source-access rows, not generic Telegram HTTP errors."""
    return "AUTH_OR_POLICY" if is_source_access_blocked(record) else fallback


def _failed_record_is_transient(record, fallback):
    if is_source_access_blocked(record):
        return False
    if str(record.get("err_type") or "").upper() != "DOWNLOAD":
        return bool(fallback)
    category = failure_playbook(record)["recovery_category"]
    if category in _NON_RETRYABLE_RECOVERY or category in _REVIEW_RECOVERY:
        return False
    if (category in _RETRYABLE_DOWNLOAD_RECOVERY
            and recovery_category(
                record.get("reason"),
                "DOWNLOAD",
                error_category=record.get("error_category"),
                http_status=record.get("http_status"),
                evidence_code=record.get("evidence_code"),
            ) in _RETRYABLE_DOWNLOAD_RECOVERY):
        return True
    return bool(fallback)


def download_retry_scope(
    reason,
    dc_id=None,
    host=None,
    *,
    queue_meta=None,
    error_category=None,
    http_status=None,
    evidence_code=None,
):
    """Return the scope for a bounded source retry, or None to park the job."""
    from bot.utils.source_session_manager import AUTH_FAILURE_CODES, is_queue_meta_auth_required

    if is_queue_meta_auth_required(queue_meta):
        return None
    if str(reason or "").strip().lower() in AUTH_FAILURE_CODES:
        return None
    category = recovery_category(
        reason,
        "DOWNLOAD",
        error_category=error_category,
        http_status=http_status,
        evidence_code=evidence_code,
    )
    if category == "source_review":
        explicit_cat = str(error_category or "").strip().lower()
        explicit_ev = str(evidence_code or "").strip().lower()
        low_reason = str(reason or "").strip().lower()
        for prefix in ("runtimeerror: ", "valueerror: "):
            low_reason = low_reason.removeprefix(prefix)
        if explicit_cat in ("signed_url_expired", "extractor_no_formats"):
            return None
        if _explicit_source_review_evidence(explicit_ev, http_status):
            return None
        if explicit_ev in ("http_403_signed_url_expired", "http_403_signed_url_expired_text", "signed_url_expired_text", "extractor_no_formats"):
            return None
        is_unclassified_download = (
            explicit_cat in ("failed", "unclassified")
            or explicit_ev in ("ambiguous_missing_or_expired_text", "unclassified")
            or low_reason.startswith(
                (
                    "unclassified download failure",
                    "yt-dlp failed to fetch media",
                    "download failed or empty file",
                )
            )
        )
        if not is_unclassified_download:
            return None
        # Ambiguous unclassified download failure without confirmed HTTP 404/410 gets a single
        # job-scoped bounded retry (MAX_JOB_RETRIES=2) without polluting host cooldown.
        return "job"
    if category not in ("transient_network", "cdn_rate_limit", "disk_pressure"):
        return None
    if host and host != "unknown" and category != "disk_pressure":
        return f"host:{host}"
    if dc_id is not None and category == "transient_network":
        return f"dc:{dc_id}"
    return "job"


def _copy_diagnostic_fields(src: dict[str, Any], dst: dict[str, Any]) -> None:
    from bot.utils.download_errors import (
        canonical_diagnostic_code,
        canonical_origin_from_record,
        is_authorized_source_record,
        legacy_unconfirmed_gone,
        safe_origin_id,
        sanitize_elapsed_ms,
        sanitize_exc_class,
        sanitize_phase,
        sanitize_retry_decision,
        sanitize_stage,
    )

    is_auth = is_authorized_source_record(src)
    legacy_review = legacy_unconfirmed_gone(src)
    err_cat = "source_review" if legacy_review else str(src.get("error_category") or "").strip().lower()
    if err_cat and "://" not in err_cat and "?" not in err_cat:
        dst["error_category"] = err_cat[:48]
        dst["diagnostic_code"] = canonical_diagnostic_code(err_cat)
    clean_status = _clean_http_status(src.get("http_status"))
    if clean_status is not None:
        dst["http_status"] = clean_status
    ev_code = "legacy_summary_unconfirmed" if legacy_review else str(src.get("evidence_code") or "").strip().lower()
    if ev_code and "://" not in ev_code and "?" not in ev_code:
        dst["evidence_code"] = ev_code[:48]
    if not is_auth:
        ext = str(src.get("extractor") or "").strip().lower()
        if ext and "://" not in ext and "?" not in ext and "/" not in ext:
            dst["extractor"] = ext[:48]
        ph = sanitize_phase(src.get("phase"))
        if ph:
            dst["phase"] = ph
        ec = sanitize_exc_class(src.get("exc_class"))
        if ec:
            dst["exc_class"] = ec
    origin = canonical_origin_from_record(src)
    if origin != "unknown":
        dst["canonical_origin"] = origin
    ver = str(src.get("ytdlp_version") or "").strip()
    if ver and "://" not in ver and "?" not in ver:
        dst["ytdlp_version"] = ver[:32]
    stage = sanitize_stage(src.get("stage"))
    if stage:
        dst["stage"] = stage
    rdec = sanitize_retry_decision(src.get("retry_decision"))
    if rdec:
        dst["retry_decision"] = rdec
    ems = sanitize_elapsed_ms(src.get("elapsed_ms"))
    if ems is not None:
        dst["elapsed_ms"] = ems
    raw_timings = src.get("stage_timings")
    if isinstance(raw_timings, dict):
        clean_t = {}
        for tk in ("preflight_ms", "resolve_ms", "download_ms", "merge_ms", "verify_ms"):
            tv = sanitize_elapsed_ms(raw_timings.get(tk))
            if tv is not None:
                clean_t[tk] = tv
        if clean_t:
            dst["stage_timings"] = clean_t
    if src.get("origin_id") or dst.get("canonical_origin"):
        dst["origin_id"] = safe_origin_id(src.get("origin_id"), origin)


def _failed_record_timestamp(value: Any) -> float | None:
    """Preserve valid historical times; unknown times must not look recent."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        timestamp = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return timestamp if math.isfinite(timestamp) and timestamp >= 0 else None


def _serialize_failed_job_record(item: dict[str, Any]) -> dict[str, Any]:
    from . import transcode as facade

    qid = item.get("queue_id")
    qid_is_tuple = isinstance(qid, tuple)
    qid_val = list(qid) if qid_is_tuple else qid

    entry = item.get("job_entry")
    ser_entry = None
    if isinstance(entry, (list, tuple)) and len(entry) >= 3:
        try:
            # JSON-safe deep conversion of tuple/list nested job_entry
            ser_entry = facade.json.loads(facade.json.dumps(entry, default=str))
        except Exception:
            ser_entry = None

    qmeta = item.get("queue_meta")
    ser_meta = None
    if isinstance(qmeta, dict):
        try:
            ser_meta = facade.json.loads(facade.json.dumps(qmeta, default=str))
        except Exception:
            ser_meta = None

    out = {
        "queue_id": qid_val,
        "queue_id_is_tuple": qid_is_tuple,
        "name": str(item.get("name") or "unknown"),
        "reason": str(item.get("reason") or "Unknown failure")[:240],
        "err_type": str(item.get("err_type") or "ERROR"),
        "category": _failed_record_category(item, str(item.get("category") or "CODEC_CONFIG")),
        "is_transient": _failed_record_is_transient(item, item.get("is_transient", False)),
        **failure_playbook(item),
        "timestamp": _failed_record_timestamp(item.get("timestamp")),
        "job_entry": ser_entry,
        "queue_meta": ser_meta,
    }
    _copy_diagnostic_fields(item, out)
    return out


def _deserialize_failed_job_record(raw: dict[str, Any]) -> dict[str, Any]:
    from . import transcode as facade

    qid = raw.get("queue_id")
    if raw.get("queue_id_is_tuple") and isinstance(qid, list):
        qid = tuple(qid)
    entry = raw.get("job_entry")
    restored_entry = None
    if isinstance(entry, list) and len(entry) >= 3:
        u_msg = tuple(entry[1]) if isinstance(entry[1], list) else entry[1]
        vfm = entry[2]
        if isinstance(vfm, list) and len(vfm) >= 5:
            m_val = tuple(vfm[2]) if isinstance(vfm[2], list) else vfm[2]
            au_val = tuple(vfm[4]) if isinstance(vfm[4], list) else vfm[4]
            vfm = (vfm[0], vfm[1], m_val, vfm[3], au_val)
        restored_entry = [entry[0], u_msg, vfm]

    reason = str(raw.get("reason") or "Unknown failure")[:240]
    err_type = str(raw.get("err_type") or "ERROR")
    cat = str(raw.get("category") or "").strip().upper()
    if not cat or "is_transient" not in raw:
        cat, is_trans = facade.classify_failure_category(reason, err_type)
    else:
        is_trans = bool(raw.get("is_transient"))

    out = {
        "queue_id": qid,
        "name": str(raw.get("name") or "unknown"),
        "reason": reason,
        "err_type": err_type,
        "category": _failed_record_category(raw, cat),
        "is_transient": _failed_record_is_transient(raw, is_trans),
        **failure_playbook(raw),
        "timestamp": _failed_record_timestamp(raw.get("timestamp")),
        "job_entry": restored_entry,
        "queue_meta": raw.get("queue_meta")
        if isinstance(raw.get("queue_meta"), dict)
        else None,
    }
    _copy_diagnostic_fields(raw, out)
    return out


class FailedRecordPersistenceError(RuntimeError):
    """A terminal job must remain queued until its failure receipt is durable."""


_MONGO_ACK_TIMEOUT_SECONDS = 10.0


def persist_failed_jobs(*, path: str | None = None) -> bool:
    """Persist `_bot.failed_jobs` atomically to disk and mirror to MongoDB `filterdb['failed_jobs']`."""
    from . import transcode as facade

    try:
        target_path = facade.FAILED_JOBS_FILE if path is None else path
        failed_list = getattr(facade._bot, "failed_jobs", None)
        if not isinstance(failed_list, list):
            failed_list = []
        valid_items = [item for item in failed_list if isinstance(item, dict)]
        if len(valid_items) > facade._MAX_FAILED_JOBS:
            facade.LOGS.warning(
                "[failed_jobs] Persisting %d failed record(s) above capacity %d without destructive truncation; "
                "inspect and clear or retry /failed entries.",
                len(valid_items),
                facade._MAX_FAILED_JOBS,
            )
        payload = [
            facade._serialize_failed_job_record(item)
            for item in valid_items
        ]
        serialized = facade.json.dumps(payload, ensure_ascii=False)
        if facade.atomic_write_text(target_path, serialized + "\n") is False:
            return False
        if path is None or target_path == facade.FAILED_JOBS_FILE:
            facade.schedule_mongo_mirror(serialized, "failed_jobs")
        return True
    except Exception as exc:
        facade.LOGS.warning("[failed_jobs] Persistence failed (%s)", type(exc).__name__)
        return False


def load_failed_jobs_from_disk(path: str | None = None) -> int:
    """Restore persistent failed jobs from `.failed_jobs.json` into `_bot.failed_jobs`."""
    from . import transcode as facade

    target_path = facade.FAILED_JOBS_FILE if path is None else path
    if not target_path or not facade.os.path.isfile(target_path):
        return 0
    try:
        with open(target_path, "r", encoding="utf-8") as fh:
            raw_text = fh.read().strip()
        if not raw_text:
            return 0
        parsed = facade.json.loads(raw_text)
        if not isinstance(parsed, list):
            return 0
        restored = [
            facade._deserialize_failed_job_record(r)
            for r in parsed
            if isinstance(r, dict)
        ]
        if len(restored) > facade._MAX_FAILED_JOBS:
            facade.LOGS.warning(
                "[failed_jobs] Loaded %d failed record(s) above capacity %d without destructive truncation; "
                "inspect and clear or retry /failed entries.",
                len(restored),
                facade._MAX_FAILED_JOBS,
            )
        facade._bot.failed_jobs = restored
        return len(restored)
    except Exception as exc:
        facade.LOGS.warning(f"[failed_jobs] Failed to load {target_path}: {exc}")
        return 0


_RECENT_FAILURE_WINDOW_SECONDS = 600


def _recent_failure_metrics(records, *, now: float) -> dict[str, int]:
    """Count only actual recent failure rows instead of lifetime retained rows."""
    recent = []
    for row in records:
        if not isinstance(row, dict) or row.get("err_type") in ("CANCELLED", "SHUTDOWN"):
            continue
        timestamp = _failed_record_timestamp(row.get("timestamp"))
        if timestamp is not None and now - _RECENT_FAILURE_WINDOW_SECONDS <= timestamp <= now:
            recent.append(row)
    return {
        "recent_failures": len(recent),
        "oom_events_recent": sum(row.get("category") == "OOM" for row in recent),
    }


# The stage task owns this witness until retirement. Never trust a newer
# coalesced generation alone: it may have removed the original receipt.
_terminal_receipt: ContextVar[tuple | None] = ContextVar("terminal_failure_receipt", default=None)


def reset_terminal_receipt():
    _terminal_receipt.set(None)


@asynccontextmanager
async def terminal_retirement_guard(qid):
    """Protect a failure receipt from concurrent config edits through queue commit."""
    from bot import config_lock
    from bot.utils import db_utils, quarantine_utils
    from . import transcode as facade

    witness = _terminal_receipt.get()
    if witness is None or witness[0] != qid:
        yield
        return
    _, store, record, snapshot, mongo_required = witness
    try:
        # Caller already owns queue_lock -> batch_lock. Retain config_lock
        # through the queue write, so Clear/Restore cannot race validation.
        async with config_lock:
            if qid in facade._bot.queue:
                if store == "failed_jobs":
                    current = next(
                        (row for row in facade._bot.failed_jobs if row is record), None
                    )
                else:
                    current = facade._bot.quarantine.get(quarantine_utils.key(qid))
                matching = current is record and current == snapshot
                if mongo_required:
                    matching = matching and bool(db_utils.database) and (
                        db_utils.mongo_mirror_status(store) == "acknowledged"
                    )
                if not matching:
                    if not facade.entime.ind_pause:
                        facade.entime.pause_indefinitely()
                    facade.LOGS.warning(
                        "[failed_jobs] Failure receipt changed before queue retirement; "
                        "queue acquisition paused, job retained"
                    )
                    raise FailedRecordPersistenceError(
                        "Failure receipt changed before queue retirement"
                    )
            yield
    finally:
        _terminal_receipt.set(None)


async def record_failure(*args, timeline_job_id=None, **kwargs):
    """Serialize file-backed failure records with restore; require generation-scoped MongoDB ack when configured."""
    import asyncio
    from bot import config_lock
    from bot.utils import db_utils, quarantine_utils
    from . import transcode as facade

    def pause_acquisition(exc):
        # Preserve an existing administrator pause and its notification.
        if not facade.entime.ind_pause:
            facade.entime.pause_indefinitely()
        facade.LOGS.warning(
            "[failed_jobs] Owner action required: %s; queue acquisition paused. "
            "Queue entry, local snapshot, and checkpoints preserved. "
            "Check storage/MongoDB health and /failed before running /pause off.",
            exc,
        )

    reset_terminal_receipt()
    mongo_active = bool(db_utils.database)
    callbacks = []
    pending_acks: dict[str, int] = {}
    unconfirmed_stores: list[str] = []

    async with config_lock:
        mirrors = []
        q_rev_before = quarantine_utils.queue_revision()
        task = asyncio.create_task(asyncio.to_thread(
            db_utils.buffered_config_write,
            mirrors,
            facade._record_failed_job,
            *args,
            **kwargs,
            _callbacks=callbacks,
        ))
        mirrors_scheduled = False

        def schedule_collected_mirrors():
            nonlocal mirrors_scheduled
            if mirrors_scheduled:
                return
            mirrors_scheduled = True
            for data, db in mirrors:
                gen = db_utils.schedule_mongo_mirror(data, db)
                if mongo_active:
                    if type(gen) is int and gen > 0:
                        pending_acks[db] = gen
                    elif db not in unconfirmed_stores:
                        unconfirmed_stores.append(db)

        try:
            result = await asyncio.shield(task)
        except asyncio.CancelledError:
            settled = (await asyncio.gather(task, return_exceptions=True))[0]
            schedule_collected_mirrors()
            if isinstance(settled, FailedRecordPersistenceError):
                pause_acquisition(settled)
            raise
        except FailedRecordPersistenceError as exc:
            schedule_collected_mirrors()
            pause_acquisition(exc)
            raise
        except BaseException:
            schedule_collected_mirrors()
            raise
        else:
            schedule_collected_mirrors()

        q_updated = quarantine_utils.queue_revision() != q_rev_before
        if mongo_active:
            required = ["failed_jobs"]
            if q_updated:
                required.append("quarantine")
            strict_default_writers = (
                facade._record_failed_job is _record_failed_job
                and facade.persist_failed_jobs is persist_failed_jobs
            )
            for store in required:
                if db_utils._has_unhydrated_mongo_keys(store) and store not in unconfirmed_stores:
                    unconfirmed_stores.append(store)
                elif strict_default_writers and store not in pending_acks and store not in unconfirmed_stores:
                    unconfirmed_stores.append(store)

        qid = args[0] if args else kwargs.get("queue_id")
        if qid in facade._bot.queue and facade._record_failed_job is _record_failed_job:
            if result is None:
                row = facade._bot.quarantine.get(quarantine_utils.key(qid))
                store = "quarantine"
            else:
                row, store = result, "failed_jobs"
            if row is None:
                exc = FailedRecordPersistenceError("Terminal failure receipt missing; queue retained")
                pause_acquisition(exc)
                raise exc
            _terminal_receipt.set((qid, store, row, facade.copy.deepcopy(row), mongo_active))

        metrics = _recent_failure_metrics(
            getattr(facade._bot, "failed_jobs", None) or (), now=facade.time.time(),
        )
        metrics["queue_length"] = len(getattr(facade._bot, "queue", None) or ())

    if mongo_active:
        if unconfirmed_stores:
            stores_label = ", ".join(sorted(set(unconfirmed_stores)))
            exc = FailedRecordPersistenceError(
                f"MongoDB mirror unavailable for {stores_label}; queue and local snapshot retained"
            )
            pause_acquisition(exc)
            raise exc
        if pending_acks:
            acked, failed_stores = await db_utils.await_mongo_mirror_acks(
                pending_acks,
                timeout=_MONGO_ACK_TIMEOUT_SECONDS,
            )
            if not acked:
                stores_label = ", ".join(sorted(set(failed_stores)))
                exc = FailedRecordPersistenceError(
                    f"MongoDB acknowledgement unconfirmed for {stores_label}; queue and local snapshot retained"
                )
                pause_acquisition(exc)
                raise exc

    for callback in callbacks:
        callback()

    # Only run optional reporting for a completed failure record. Cancellation
    # and shutdown are normal lifecycle events, not failed encode alerts.
    if kwargs.get("err_type") not in ("CANCELLED", "SHUTDOWN"):
        try:
            from bot.utils import job_timeline

            qid = args[0] if args else kwargs.get("queue_id")
            name = args[1] if len(args) > 1 else kwargs.get("name")
            reason = args[2] if len(args) > 2 else kwargs.get("reason")
            jid = timeline_job_id or qid
            if job_timeline.is_enabled() and jid is not None:
                await asyncio.to_thread(
                    job_timeline.record_event,
                    str(jid),
                    "failed",
                    detail=str(reason or "")[:160],
                    meta={"name": str(name or "")},
                    persist=True,
                )
        except Exception:  # noqa: BLE001 - optional media report
            pass
        try:
            from bot.utils import alerts_hub

            if alerts_hub.is_enabled():
                await alerts_hub.evaluate_and_notify(metrics)
        except Exception:  # noqa: BLE001 - optional notification
            pass
    return result


def _record_failed_job(
    queue_id: Any,
    name: str,
    reason: str,
    *,
    job_val: Any = None,
    err_type: str = "ERROR",
    error_category: str | None = None,
    evidence_code: str | None = None,
    http_status: int | None = None,
    extractor: str | None = None,
    ytdlp_version: str | None = None,
    stage: str | None = None,
    phase: str | None = None,
    exc_class: str | None = None,
    retry_decision: str | None = None,
    elapsed_ms: float | None = None,
    stage_timings: dict[str, Any] | None = None,
    notices=(),
    _callbacks=None,
) -> dict | None:
    """Record a categorized failed job entry in `_bot.failed_jobs` and persist to disk/Mongo."""
    from . import transcode as facade

    failed_list = getattr(facade._bot, "failed_jobs", None)
    if not isinstance(failed_list, list):
        failed_list = []
        facade._bot.failed_jobs = failed_list

    # Never evict an older recoverable job merely to retire a new one.
    previous = list(failed_list)
    remaining = [item for item in failed_list if item.get("queue_id") != queue_id]
    if len(remaining) >= facade._MAX_FAILED_JOBS:
        raise FailedRecordPersistenceError(
            "Failed-record capacity reached; queue and existing receipts retained"
        )
    failed_list[:] = remaining

    snapshot = None
    if isinstance(job_val, (list, tuple)) and len(job_val) >= 3:
        try:
            u_id = (
                job_val[1][0]
                if isinstance(job_val[1], (list, tuple)) and job_val[1]
                else None
            )
            snapshot = [job_val[0], (u_id, None), facade.copy.deepcopy(job_val[2])]
        except Exception:
            snapshot = None

    meta_snap = None
    try:
        meta_map = getattr(facade._bot, "queue_meta", None)
        if (
            isinstance(meta_map, dict)
            and queue_id in meta_map
            and isinstance(meta_map[queue_id], dict)
        ):
            meta_snap = facade.copy.deepcopy(meta_map[queue_id])
    except Exception:
        meta_snap = None

    from bot.utils.download_errors import (
        canonical_diagnostic_code,
        canonical_origin_from_record,
        opaque_origin_id,
        sanitize_elapsed_ms,
        sanitize_exc_class,
        sanitize_phase,
        sanitize_retry_decision,
        sanitize_stage,
    )
    from bot.utils.media_registry import classify_media_error

    from bot.utils.source_session_manager import is_queue_meta_auth_required

    is_auth_rec = is_queue_meta_auth_required(meta_snap)
    clean_status = _clean_http_status(http_status)
    clean_ev = ""
    if isinstance(evidence_code, str):
        cand_ev = evidence_code.strip().lower()
        if cand_ev and "://" not in cand_ev and "?" not in cand_ev and "/" not in cand_ev:
            clean_ev = cand_ev[:48]
    cat, is_trans = facade.classify_failure_category(
        str(reason or ""), str(err_type or "ERROR")
    )
    recovery = recovery_category(
        reason,
        err_type,
        error_category=error_category,
        http_status=clean_status,
        evidence_code=clean_ev or None,
    )
    if recovery in ("permanent_source_gone", "auth_or_policy", "session_expired"):
        is_trans = False
    clean_ext = ""
    if not is_auth_rec and isinstance(extractor, str):
        cand_ext = extractor.strip().lower()
        if cand_ext and "://" not in cand_ext and "?" not in cand_ext and "/" not in cand_ext:
            clean_ext = cand_ext[:48]
    media_cat = ""
    ytdlp_ver = str(ytdlp_version or "").strip()[:32]
    if str(err_type or "").upper() == "DOWNLOAD":
        explicit_cat = str(error_category or "").strip().lower()
        if explicit_cat and "://" not in explicit_cat and "?" not in explicit_cat:
            media_cat = explicit_cat[:48]
        else:
            classified_dl = classify_media_error(str(reason or ""), http_status=clean_status)
            media_cat = classified_dl["category"]
            if not clean_ev:
                clean_ev = str(classified_dl.get("evidence_code") or "").strip().lower()[:48]
        if not ytdlp_ver:
            try:
                import yt_dlp.version

                ytdlp_ver = str(yt_dlp.version.__version__)
            except Exception:
                ytdlp_ver = ""
    failure = {
        "queue_id": queue_id,
        "name": str(name or "unknown"),
        "reason": str(reason or "Unknown failure")[:240],
        "err_type": str(err_type or "ERROR"),
        "category": cat,
        "is_transient": is_trans,
        "recovery_category": recovery,
        "recovery_action": RECOVERY_ACTIONS[recovery],
        "timestamp": facade.time.time(),
        "job_entry": snapshot,
        "queue_meta": meta_snap,
    }
    if media_cat:
        failure["error_category"] = media_cat
        failure["diagnostic_code"] = canonical_diagnostic_code(media_cat)
    if clean_ev:
        failure["evidence_code"] = clean_ev
    if clean_status is not None:
        failure["http_status"] = clean_status
    if clean_ext:
        failure["extractor"] = clean_ext
    if ytdlp_ver:
        failure["ytdlp_version"] = ytdlp_ver
    clean_stage = sanitize_stage(stage)
    if clean_stage:
        failure["stage"] = clean_stage
    if not is_auth_rec:
        clean_phase = sanitize_phase(phase)
        if clean_phase:
            failure["phase"] = clean_phase
        clean_exc = sanitize_exc_class(exc_class)
        if clean_exc:
            failure["exc_class"] = clean_exc
    clean_rdec = sanitize_retry_decision(retry_decision)
    if clean_rdec:
        failure["retry_decision"] = clean_rdec
    clean_ems = sanitize_elapsed_ms(elapsed_ms)
    if clean_ems is not None:
        failure["elapsed_ms"] = clean_ems
    if isinstance(stage_timings, dict):
        clean_t = {}
        for tk in ("preflight_ms", "resolve_ms", "download_ms", "merge_ms", "verify_ms"):
            tv = sanitize_elapsed_ms(stage_timings.get(tk))
            if tv is not None:
                clean_t[tk] = tv
        if clean_t:
            failure["stage_timings"] = clean_t
    if is_auth_rec:
        raw_auth_url = ""
        try:
            src_info = snapshot[2][4]
            if isinstance(src_info, (list, tuple)) and len(src_info) >= 2 and isinstance(src_info[1], str):
                raw_auth_url = src_info[1]
        except (TypeError, IndexError):
            raw_auth_url = ""
        failure["canonical_origin"] = "authorized-source"
        failure["origin_id"] = opaque_origin_id(raw_auth_url or "authorized-source")
    else:
        origin = canonical_origin_from_record(failure)
        if origin != "unknown":
            failure["canonical_origin"] = origin
            failure["origin_id"] = opaque_origin_id(origin)
    # Persist and emit the same proven source-access category as the UI.
    # Do not infer site authentication from generic Telegram errors.
    if is_source_access_blocked(failure):
        cat = failure["category"] = "AUTH_OR_POLICY"
        is_trans = failure["is_transient"] = False
        failure["recovery_category"] = "auth_or_policy"
        failure["recovery_action"] = RECOVERY_ACTIONS["auth_or_policy"]
    # Quarantine admission and owner notices consume the live retry flag
    # before persistence. Use the same evidence-based projection as the
    # serialized/restored record so a stale text hint cannot disagree.
    is_trans = failure["is_transient"] = _failed_record_is_transient(failure, is_trans)
    failed_list.append(failure)
    from bot.utils import db_utils, quarantine_utils
    from bot.utils.smart_ops import outcome

    prev_quarantine = (
        dict(facade._bot.quarantine)
        if isinstance(getattr(facade._bot, "quarantine", None), dict)
        else {}
    )
    prev_q_rev = quarantine_utils.queue_revision()
    prev_q_store_existed = quarantine_utils.STORE.exists()
    mirror_buf = db_utils._mirror_buffer.get()
    prev_mirror_len = len(mirror_buf) if mirror_buf is not None else None

    item = failed_list[-1]
    failure_record = item
    held = quarantine_utils.record(item)
    if held:
        failed_list.pop()
        item = None

    def _rollback_failed_write():
        failed_list[:] = previous
        q_rolled_back = True
        if quarantine_utils.queue_revision() != prev_q_rev:
            q_rolled_back = quarantine_utils.restore_snapshot(
                prev_quarantine,
                prev_q_rev,
                store_existed=prev_q_store_existed,
            )
        if q_rolled_back and mirror_buf is not None and prev_mirror_len is not None:
            del mirror_buf[prev_mirror_len:]

    def notify():
        import asyncio
        from bot.utils.webhook_utils import emit

        if err_type not in ("SHUTDOWN", "CANCELLED"):
            outcome(True)
            emit("encode_failed", name=str(name or "unknown"), category=cat)
        if held:
            emit("quarantined", name=str(name or "unknown"), category=cat)
        if snapshot and err_type not in ("CANCELLED", "SHUTDOWN", "BLOAT_GUARD") and (
            notices or not is_trans or cat == "OOM" or err_type == "ENCODE"
        ):
            from bot.utils.bot_utils import track_background_task
            from bot.workers.handlers.e_callbacks import retry_notice
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                return
            notice = retry_notice(failure_record, notices, can_retry=False) if held else retry_notice(failure_record, notices)
            track_background_task(notice, name="owner_retry_notice")

    try:
        persisted = facade.persist_failed_jobs()
    except Exception as exc:
        _rollback_failed_write()
        raise FailedRecordPersistenceError(
            "Failed-record write unavailable; queue retained"
        ) from exc
    if persisted is False:
        _rollback_failed_write()
        raise FailedRecordPersistenceError("Failed-record write unavailable; queue retained")
    if _callbacks is None:
        notify()
    else:
        _callbacks.append(notify)
    return item


def _retry_record(meta) -> dict:
    retry = meta.get("retry") if isinstance(meta, dict) else None
    return retry if isinstance(retry, dict) else {}


def _retry_number(value) -> float:
    if type(value) not in (int, float):
        return 0.0
    try:
        deadline = float(value)
    except OverflowError:
        return 0.0
    return deadline if math.isfinite(deadline) and deadline > 0 else 0.0


def retry_attempts(qid) -> int:
    from . import transcode as facade

    retry = facade._retry_record(facade._bot.queue_meta.get(qid))
    attempts = retry.get("attempts")
    return max(
        facade._job_attempts.get(qid, 0), attempts if type(attempts) is int else 0
    )


def retry_deadlines(*, now=None, include_reentry=True) -> dict[str, float]:
    from . import transcode as facade

    now = facade.time.time() if now is None else now
    deadlines = {
        key: deadline
        for key, deadline in facade._scope_cooldowns.items()
        if deadline + 1800 > now
    }
    for meta in facade._bot.queue_meta.values():
        retry = meta.get("retry") if isinstance(meta, dict) else None
        if not isinstance(retry, dict):
            continue
        scope = retry.get("scope")
        if isinstance(scope, str) and scope != "job":
            deadline = facade._retry_number(
                retry.get("scope_until", retry.get("eligible_at"))
            )
            deadlines[scope] = max(deadline, deadlines.get(scope, 0))
    if include_reentry:
        for scope, deadline in facade._scope_reentry.items():
            if deadline > now:
                deadlines[scope] = max(deadline, deadlines.get(scope, 0))
    return deadlines


def _job_failure_scopes(qid):
    from . import transcode as facade

    meta = facade._bot.queue_meta.get(qid) or {}
    scopes = {f"source_chat:{qid[0]}"} if isinstance(qid, tuple) and qid else set()
    if isinstance(meta, dict) and meta.get("dc_id") is not None:
        scopes.add(f"dc:{meta['dc_id']}")
    if isinstance(meta, dict):
        scopes.update(f"dest:{target}" for target in (meta.get("upload_targets") or ()))
    scope = facade._retry_record(meta).get("scope")
    if isinstance(scope, str) and scope != "job":
        scopes.add(scope)
    return scopes


def retry_eligible_at(qid, deadlines=None) -> float:
    from . import transcode as facade

    if deadlines is None:
        deadlines = facade.retry_deadlines()
    own = facade._retry_number(
        facade._retry_record(facade._bot.queue_meta.get(qid)).get("eligible_at")
    )
    if not deadlines:
        return own
    return max(
        own,
        max(
            (deadlines.get(scope, 0) for scope in facade._job_failure_scopes(qid)),
            default=0.0,
        ),
    )


def get_next_retry_wake_seconds(queue) -> float | None:
    from . import transcode as facade

    now = facade.time.time()
    deadlines = facade.retry_deadlines(now=now)
    future = (facade.retry_eligible_at(qid, deadlines) - now for qid in queue)
    return min((delay for delay in future if delay > 0), default=None)


def _stagger_retry_scope(qid, *, now=None):
    from . import transcode as facade

    now = facade.time.time() if now is None else now
    deadlines = facade.retry_deadlines(now=now, include_reentry=False)
    for scope in facade._job_failure_scopes(qid) & deadlines.keys():
        if deadlines[scope] <= now < deadlines[scope] + 1800:
            facade._scope_reentry[scope] = now + facade.random.uniform(1, 3)


def defer_retry(qid, reason: str, *, scope="job", now=None, cooldown_only=False) -> bool:
    from . import transcode as facade

    if qid not in facade.get_queue():
        return False
    # A typed, process-local circuit admission denial is not an attempted
    # transfer. It must not exhaust the real download retry budget.
    cooldown_only = cooldown_only is True and reason == "Media host cooling down"
    attempts = facade.retry_attempts(qid) + (0 if cooldown_only else 1)
    if not cooldown_only and attempts >= facade.MAX_JOB_RETRIES:
        return False
    now = facade.time.time() if now is None else now
    for mapping in (facade._scope_cooldowns, facade._scope_reentry):
        for key, expiry in list(mapping.items()):
            if expiry + 1800 < now:
                del mapping[key]
    # A half-open probe may hold admission without an open-until timestamp.
    # Wait briefly even in that case; never spin at an expired deadline.
    deadline = now + (3 if cooldown_only else min(
        1800, 60 * 2 ** min(attempts - 1, 4) * facade.random.uniform(0.85, 1.15)
    ))
    if scope.startswith("host:"):
        from bot.utils.host_circuit_breaker import breaker

        deadline = max(deadline, now + breaker.cooldown(scope.removeprefix("host:")))
    if scope != "job":
        deadline = max(deadline, facade._scope_cooldowns.get(scope, 0))
        facade._scope_cooldowns[scope] = deadline
    facade._bot.queue_meta.setdefault(qid, {})["retry"] = {
        "eligible_at": deadline,
        "scope_until": deadline,
        "scope": scope,
        "attempts": attempts,
        "last_reason": RECOVERY_ACTIONS[recovery_category(reason)] if scope.startswith("host:") else reason[:160],
    }
    if attempts:
        facade._job_attempts[qid] = attempts
    from bot.utils.queue_utils import bump_queue_version

    bump_queue_version()
    return True


def upload_retry_scope(results) -> str:
    targets = {
        getattr(r, "destination", None)
        for r in results
        if getattr(r, "retryable", False)
    }
    targets.discard(None)
    return f"dest:{targets.pop()}" if len(targets) == 1 else "job"


def get_next_processable_job(
    queue, *, exclude_qids=None, claim=False, candidate_filter=None, observe_retry=None,
):
    """
    Inspects queue items in their existing FIFO order and returns the first
    job that the current deployment can actually process.

    Unsupported URL/torrent jobs (requiring external daemons that are offline)
    and jobs currently in-flight in Stage 3 (`upload_pipeline.in_flight_qids`)
    are bypassed without deleting or mutating them in MongoDB.

    Returns:
        (queue_id, job_entry) if a processable job is found, else (None, None).
    """
    from . import transcode as facade

    from bot.utils.db_utils import queue_write_pending, unhydrated_queue_stores
    from bot.workers.uploaders.receipts import needs_reconciliation

    if not queue or unhydrated_queue_stores() or queue_write_pending():
        return None, None
    if (
        getattr(facade._bot, "draining", False)
        or getattr(facade._bot, "abtest_active", False)
        or "maintenance" in getattr(facade._bot, "paused", [])
    ):
        return None, None
    from bot.utils.queue_scheduler import mode

    policy = mode(facade._bot)
    schedule = policy != "fifo" or any(
        getattr(facade._bot, k, False)
        for k in ("quick_wins_first", "series_grouping_enabled", "day_night_size_split")
    )
    excluded = set(exclude_qids) if exclude_qids is not None else set()
    try:
        from bot.workers.auto.pipeline import upload_pipeline

        excluded.update(upload_pipeline.in_flight_qids)
    except Exception:
        pass
    deadlines = facade.retry_deadlines()
    now = facade.time.time()

    from bot.utils.host_circuit_breaker import anomaly_brake, breaker
    from bot.utils.host_telemetry import normalize_host
    from bot.utils.web_subs import missing

    host_deadlines = {
        scope[5:]: until for scope, until in deadlines.items() if scope.startswith("host:") and until > now
    }
    brake_hosts: set[str] = set()
    for circuit in breaker.snapshot():
        if circuit["cooldown_s"]:
            host = circuit["host"]
            host_deadlines[host] = max(host_deadlines.get(host, 0), now + circuit["cooldown_s"])
    for b_row in anomaly_brake.snapshot():
        if b_row["cooldown_s"]:
            host = b_row["host"]
            brake_hosts.add(host)
            host_deadlines[host] = max(host_deadlines.get(host, 0), now + b_row["cooldown_s"])

    def iter_eligible():
        for q_id, q_val in queue.items():
            row = facade._bot.queue_meta.get(q_id)
            if isinstance(row, dict) and (row.get("host_paused") or needs_reconciliation(row)):
                continue
            if q_id in excluded:
                continue
            eligible_at = facade.retry_eligible_at(q_id, deadlines)
            if eligible_at > now:
                if observe_retry is not None:
                    observe_retry(eligible_at)
                continue
            if candidate_filter is not None and not candidate_filter(q_id, q_val):
                continue
            try:
                # Structure: [name, (sender_id, message), (v, f, m, n, (ani, uri))]
                v_f = q_val[2]
                m_spec = v_f[2] if len(v_f) > 2 else None
                au = v_f[4]
                uri = au[1]
            except (IndexError, KeyError, TypeError):
                m_spec = None
                uri = None

            # Processable jobs: Telegram uploads (no uri) OR uri jobs whose download backend is ready
            # (qbit w/ sqs, aria2 w/ sas, or direct HTTP(S) fallback when aria2 isn't running).
            uri_str = str(uri or "").strip()
            if uri_str:
                backend = str(m_spec[0]).lower() if isinstance(m_spec, (list, tuple)) and m_spec else ""
                is_http_uri = uri_str.lower().startswith(("http://", "https://"))
                if is_http_uri and host_deadlines:
                    primary_host = normalize_host(uri_str)
                    host_deadline = host_deadlines.get(primary_host, 0)
                    if host_deadline > now:
                        from bot.utils.host_circuit_breaker import mirrors as _candidate_mirrors

                        alt_mirrors = _candidate_mirrors(uri_str)
                        primary_reason = breaker.host_reason(primary_host)
                        has_healthy_mirror = (
                            bool(alt_mirrors)
                            and primary_host not in brake_hosts
                            and primary_reason not in ("401", "403")
                            and any(host_deadlines.get(normalize_host(m), 0) <= now for m in alt_mirrors)
                        )
                        if not has_healthy_mirror:
                            if observe_retry is not None:
                                observe_retry(host_deadline)
                            continue
                if backend == "qbit":
                    backend_ready = bool(getattr(facade._bot, "sqs", False))
                elif backend in ("http", "yt-dlp"):
                    backend_ready = is_http_uri
                elif backend == "aria2":
                    backend_ready = bool(getattr(facade._bot, "sas", False)) or is_http_uri
                else:
                    backend_ready = False
            else:
                backend_ready = True

            if backend_ready:
                if isinstance(row, dict) and (row.get("subtitle_missing") or missing(row)):
                    if (claim or facade.queue_lock.owned_by_current_task()) and not row.get("subtitle_missing"):
                        facade._bot.queue_meta[q_id] = dict(row, subtitle_missing=True)
                        from bot.utils.queue_utils import bump_queue_version

                        bump_queue_version()
                    continue
                if facade._bot.quarantine:
                    from bot.utils.quarantine_utils import key as quarantine_key

                    if facade._bot.quarantine.get(quarantine_key(q_id), {}).get("held"):
                        continue
                yield q_id, q_val

    eligible = iter_eligible()
    if not schedule:
        return next(eligible, (None, None))

    from bot.utils.queue_intel import choose

    # Hybrid/SJF without series grouping already chooses in one pass. Don't
    # materialize a second queue-sized list before that streaming selection.
    if policy != "fifo" and not getattr(facade._bot, "series_grouping_enabled", False):
        return choose(eligible, facade._bot, claim=claim, now=now)
    return choose(list(eligible), facade._bot, claim=claim, now=now)


async def _prepare_retry_state(
    queue_id,
    download,
    download_ready: bool,
    dl: str | None,
    self_cached: bool,
    using_cached_self: bool,
    used_prefetch: bool = False,
) -> tuple[bool, bool]:
    """Determine whether ejob state & downloaded input should survive a transient retry."""
    from . import transcode as facade

    if facade.ejob.pending() is None:
        if getattr(facade.ejob, "prev_dl_client", None) is download:
            facade.ejob.prev_dl_client = None
        return False, False
    reusable_dl = bool(
        download_ready
        and dl
        and await file_io(facade.file_exists, dl)
        and (
            (
                download is not None
                and (
                    self_cached
                    or using_cached_self
                    or getattr(facade.ejob, "prev_dl_client", None) is download
                )
                and not getattr(download, "download_error", None)
                and not getattr(download, "is_cancelled", False)
            )
            or used_prefetch
        )
    )
    if reusable_dl:
        if download is not None:
            facade.ejob.prev_dl_client = download
        await facade.cache_dl(cached=True, active_queue_id=queue_id)
        return True, True
    if (
        download is not None
        and getattr(facade.ejob, "prev_dl_client", None) is download
    ):
        facade.ejob.prev_dl_client = None
    return True, False
