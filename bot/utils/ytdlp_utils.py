"""Bounded media intake with flat collection extraction, dedup, live telemetry, and parent-side muxing.

No credentials, cookies, headers, or media URLs are ever placed on the command line.
"""

from __future__ import annotations

from bot.utils.process_lifecycle import reap_child, spawn_child
import asyncio
import contextlib
import hashlib
import importlib.util
import json
import math
import os
import re
import shutil
import signal
import site
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from bot import LOGS
from bot.config import _bot, conf
from bot.utils import media_registry
from bot.utils.download_errors import (
    REPORTED_SOURCE_ACCESS_CATEGORIES, ReportedSourceAccessFailure, ReportedSourceReviewFailure,
    is_explicit_source_review_evidence,
)
from bot.utils.file_io import temporary_directory
from bot.utils.media_profile import inspect_local_media
from bot.web.intake import (
    resolve_and_validate_public_http_url,
    validate_public_http_url,
)
from bot.web.ops import APIError

MIN_HEIGHT = 144
MAX_HEIGHT = 4320
MAX_PLAYLIST_ITEMS_LIMIT = media_registry.MAX_PLAYLIST_ITEMS_LIMIT
DEFAULT_MAX_PLAYLIST_ITEMS = MAX_PLAYLIST_ITEMS_LIMIT
VALID_ORDERS = frozenset({"as-listed", "newest", "oldest"})

_TRACKING_PARAMS = media_registry.TRACKING_PARAMS
_BUNKR_DOMAINS = frozenset(media_registry.BUNKR_DOMAINS)

_fallback_extractor: Callable[..., Any] | None = None


def register_fallback_extractor(fn: Callable[..., Any] | None) -> None:
    """Register an optional fallback collection extractor (e.g. gallery-dl adapter)."""
    global _fallback_extractor
    _fallback_extractor = fn


def has_gallery_dl() -> bool:
    """Return True only if the optional gallery-dl package is installed."""
    return bool(importlib.util.find_spec("gallery_dl"))


def _default_quality() -> str | int:
    raw = getattr(_bot, "ytdlp_default_quality", "best")
    try:
        return parse_quality(raw)
    except ValueError:
        return "best"


def parse_quality(height: Any = None) -> str | int:
    """Parse yt-dlp quality selector: 'best' (uncapped) or integer height 144..4320."""
    if height is None or (isinstance(height, str) and not height.strip()):
        raw = getattr(_bot, "ytdlp_default_quality", "best")
        if raw is None or str(raw).strip().lower() in ("", "best", "max", "uncapped", "0"):
            return "best"
        height = raw
    if isinstance(height, bool):
        raise ValueError("Choose 'best' or a maximum height between 144 and 4320")  # noqa: TRY004
    text = str(height).strip().lower()
    if text in ("best", "max", "uncapped", "0"):
        return "best"
    if text.endswith("p") and text[:-1].isdigit():
        text = text[:-1]
    if text.isdigit():
        val = int(text)
        if MIN_HEIGHT <= val <= MAX_HEIGHT:
            return val
    raise ValueError("Choose 'best' or a maximum height between 144 and 4320")


def _normalize_url_scheme(raw_url: str) -> str:
    """Lowercase only the HTTP(S) scheme prefix, preserving path/query casing and padding."""
    return media_registry.normalize_url_scheme(raw_url)


async def validate(url: str, height: Any = None) -> tuple[str, str | int]:
    """Validate public HTTP(S) URL, quality selection, and yt-dlp availability."""
    url = _normalize_url_scheme(
        await resolve_and_validate_public_http_url(url, fail_closed_on_dns_error=True)
    )
    quality = parse_quality(height)
    if not await asyncio.to_thread(importlib.util.find_spec, "yt_dlp"):
        raise ValueError(
            "yt-dlp is not installed. Install the optional yt-dlp package to use -yt."
        )
    return url, quality


def normalize_media_url(raw_url: str) -> str:
    """Normalize HTTP(S) URL deterministically for comparison and queue metadata."""
    return media_registry.normalize_media_url(raw_url)


def dedup_url_key(raw_url: str) -> str:
    """Stable dedup key unifying http/https, www/m/regional subdomains, mirrors, and embeds."""
    return media_registry.dedup_url_key(raw_url)


_MULTI_SITE_EXTRACTORS = frozenset(
    {"generic", "html5", "kvs", "kvs:html5", "generic_kvs", "chibisafe", "chibisafe:album"}
)


def canonical_item_id(entry: dict[str, Any]) -> str:
    """Build canonical extractor+ID key when available, else normalized URL hash key."""
    extractor = media_registry.canonical_extractor_name(
        str(entry.get("extractor") or entry.get("extractor_key") or entry.get("ie_key") or "")
    )
    vid = str(entry.get("id") or "").strip()
    if extractor and vid and extractor not in _MULTI_SITE_EXTRACTORS:
        safe_id = re.sub(r"\s+", "_", vid)[:120]
        return f"ytdlp:{extractor}:{safe_id}"
    return dedup_url_key(str(entry.get("url") or entry.get("canonical_url") or ""))


def entry_dedup_keys(entry: dict[str, Any]) -> set[str]:
    """Return all canonical dedup identifiers representing a single video entry."""
    keys: set[str] = set()
    cid = canonical_item_id(entry)
    if cid:
        keys.add(cid)
    uid = str(entry.get("file_unique_id") or "").strip()
    if uid:
        keys.add(uid)
    for url_field in ("canonical_url", "url", "yt_url", "source_url", "webpage_url"):
        raw = entry.get(url_field)
        if isinstance(raw, str) and raw.strip():
            uk = dedup_url_key(raw)
            if uk:
                keys.add(uk)
    return keys


def _queue_entry_dedup_keys(item: Any, meta: Any) -> set[str]:
    """Extract canonical dedup keys from one queued entry and its metadata."""
    keys: set[str] = set()
    if isinstance(item, (list, tuple)) and len(item) >= 3:
        try:
            au = item[2][4]
            uri = au[1] if isinstance(au, (list, tuple)) and len(au) >= 2 else None
        except (IndexError, TypeError):
            uri = None
        if isinstance(uri, str) and uri.lower().startswith(("http://", "https://")):
            uk = dedup_url_key(uri)
            if uk:
                keys.add(uk)
    if isinstance(meta, dict):
        uid = str(meta.get("file_unique_id") or "").strip()
        if uid:
            keys.add(uid)
        for field in ("yt_url", "source_url"):
            raw = meta.get(field)
            if isinstance(raw, str) and raw.strip():
                uk = dedup_url_key(raw)
                if uk:
                    keys.add(uk)
        if meta.get("yt_extractor") and meta.get("yt_id"):
            ext_norm = media_registry.canonical_extractor_name(str(meta["yt_extractor"]))
            if ext_norm and ext_norm not in _MULTI_SITE_EXTRACTORS:
                keys.add(
                    canonical_item_id(
                        {"extractor": meta["yt_extractor"], "id": meta["yt_id"]}
                    )
                )
    return keys


def looks_like_collection_url(raw_url: str) -> bool:
    """Heuristic detection for playlist/channel/profile/model/album video-listing URLs."""
    return media_registry.looks_like_collection_url(raw_url)


def unique_queue_filename(
    title: str,
    existing_names: set[str],
    fallback_prefix: str = "video",
) -> str:
    """Sanitize an extracted video title into a unique .mkv filename."""
    from bot.utils import media_naming

    stem = media_naming.sanitize_title_stem(title, unquote_url=False, strip_site_suffix=True)
    if not stem:
        digest = hashlib.sha256(str(title or "").encode("utf-8", errors="ignore")).hexdigest()[:8]
        stem = f"{fallback_prefix}_{digest}"
    return media_naming.disambiguate_filename(stem, ".mkv", existing_names)


def configured_url_dedup_scope() -> str:
    return "queue_only" if getattr(_bot, "queue_dedup_scope", None) == "queue_only" else "both"


def collect_existing_dedup_keys(
    queue: dict[Any, Any] | None = None,
    queue_meta: dict[Any, Any] | None = None,
    history_seen: dict[str, Any] | None = None,
    history_records: Any = (),
    *,
    scope: str = "both",
) -> set[str]:
    """Gather canonical dedup keys from active queue and/or encode history."""
    keys: set[str] = set()
    include_queue = scope not in ("history", "history_only")
    include_history = scope not in ("queue", "queue_only")
    if include_queue:
        for qid, item in (queue or {}).items():
            meta = (queue_meta or {}).get(qid)
            keys.update(_queue_entry_dedup_keys(item, meta))
    if include_history:
        if isinstance(history_seen, dict):
            for uid in history_seen:
                text = str(uid or "").strip()
                if text:
                    keys.add(text)
        from bot.utils.history_utils import (
            completed_history_input_uid, completed_telegram_output_uid, is_completed_history_record,
        )

        for rec in history_records or ():
            if not is_completed_history_record(rec):
                continue
            uid = completed_history_input_uid(rec)
            if uid:
                keys.add(uid)
            # The outgoing Telegram file has its own UID, distinct from the
            # input. Match it in queue cleanup exactly as single-file intake
            # does, without treating names/sizes or failed deliveries as proof.
            output_uid = completed_telegram_output_uid(rec)
            if output_uid:
                keys.add(output_uid)
            for field in ("yt_url", "source_url"):
                raw = rec.get(field)
                if isinstance(raw, str) and raw.strip():
                    uk = dedup_url_key(raw)
                    if uk:
                        keys.add(uk)
            if rec.get("yt_extractor") and rec.get("yt_id"):
                ext_norm = media_registry.canonical_extractor_name(str(rec["yt_extractor"]))
                if ext_norm and ext_norm not in _MULTI_SITE_EXTRACTORS:
                    keys.add(
                        canonical_item_id(
                            {"extractor": rec["yt_extractor"], "id": rec["yt_id"]}
                        )
                    )
    return keys


def find_duplicate_queue_qids(
    queue: dict[Any, Any] | None,
    queue_meta: dict[Any, Any] | None,
    history_seen: dict[str, Any] | None = None,
    history_records: Any = (),
    *,
    protected_qids: Any = (),
    scope: str = "both",
) -> list[Any]:
    """Return non-protected, non-forced duplicate queue IDs per the configured dedup scope."""
    norm_scope = str(scope or "both").strip().lower()
    if norm_scope not in ("both", "queue", "queue_only", "history", "history_only"):
        norm_scope = "both"
    include_queue = norm_scope not in ("history", "history_only")
    include_history = norm_scope not in ("queue", "queue_only")

    q_map = queue or {}
    meta_map = queue_meta or {}
    from bot.workers.uploaders.receipts import has_receipt_state

    protected = set(protected_qids or ())
    # Recovery receipts may be pending or confirmed before a restart. A
    # duplicate cleanup must not remove the only durable settlement record.
    protected.update(qid for qid in q_map if has_receipt_state(meta_map.get(qid)))
    seen = (
        collect_existing_dedup_keys(
            history_seen=history_seen,
            history_records=history_records,
            scope="history",
        )
        if include_history
        else set()
    )
    if include_queue:
        for qid in protected:
            if qid in q_map:
                seen.update(_queue_entry_dedup_keys(q_map[qid], meta_map.get(qid)))
    to_remove: list[Any] = []
    for qid, item in q_map.items():
        if qid in protected:
            continue
        meta = meta_map.get(qid)
        item_keys = _queue_entry_dedup_keys(item, meta)
        if isinstance(meta, dict) and meta.get("force_dup"):
            if include_queue:
                seen.update(item_keys)
            continue
        if item_keys and (item_keys & seen):
            to_remove.append(qid)
        elif include_queue:
            seen.update(item_keys)
    return to_remove


def partition_duplicates(
    items: list[dict[str, Any]],
    queue: dict[Any, Any] | None = None,
    queue_meta: dict[Any, Any] | None = None,
    history_seen: dict[str, Any] | None = None,
    history_records: Any = (),
    *,
    scope: str = "both",
    known_keys: set[str] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Split extracted items into (new_items, duplicate_items), also deduplicating within the batch."""
    seen = known_keys if known_keys is not None else collect_existing_dedup_keys(
        queue=queue,
        queue_meta=queue_meta,
        history_seen=history_seen,
        history_records=history_records,
        scope=scope,
    )
    fresh: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for item in items:
        item_keys = entry_dedup_keys(item)
        if item_keys & seen:
            skipped.append(item)
            continue
        seen.update(item_keys)
        fresh.append(item)
    return fresh, skipped


def effective_concurrent_fragments(requested: Any = None, *, url: str = "") -> int:
    """Bound concurrent fragment downloads to [1, 12] scaled to container RAM headroom and host policy."""
    raw = (
        getattr(_bot, "ytdlp_concurrent_fragments", 6)
        if requested is None
        else requested
    )
    try:
        target = int(raw)
    except (TypeError, ValueError):
        target = 6
    target = max(1, min(12, target))
    if url:
        policy = media_registry.get_host_policy(url)
        target = min(target, policy.concurrent_fragments)
    try:
        from bot.utils.telemetry import is_low_ram_container, read_container_memory

        mem = read_container_memory(cache_ttl_s=0.5)
        pct = float(mem.get("pressure_pct", mem.get("pct", 0.0)) or 0.0)
        avail_bytes = mem.get("available_bytes")
        if avail_bytes is None:
            avail_bytes = mem.get("free_bytes")
        if avail_bytes is None and mem.get("limit_bytes") and mem.get("used_bytes") is not None:
            avail_bytes = max(0, int(mem["limit_bytes"]) - int(mem["used_bytes"]))
        if pct >= 90.0 or (avail_bytes is not None and avail_bytes < (128 << 20)):
            return 1
        if pct >= 82.0 or (avail_bytes is not None and avail_bytes < (200 << 20)):
            return min(target, 2)
        if is_low_ram_container():
            try:
                from bot.workers.encoders.encode import get_all_active_encoders

                if get_all_active_encoders():
                    target = min(target, 2)
            except Exception:
                pass
        if pct >= 75.0 or (avail_bytes is not None and avail_bytes < (300 << 20)):
            return min(target, 4)
    except (OSError, ValueError, TypeError, KeyError, RuntimeError):
        return target
    return target


def effective_buffer_size() -> int:
    """Return bounded worker streaming buffer size in bytes (default 256 KiB, range 64 KiB..1 MiB)."""
    raw = os.environ.get("YTDLP_BUFFER_SIZE")
    try:
        val = int(raw) if raw not in (None, "") else 262144
    except (TypeError, ValueError):
        val = 262144
    return max(65536, min(1048576, val))


def effective_http_chunk_size() -> int:
    """Return bounded yt-dlp HTTP chunk size in bytes (default 10 MiB, range 1 MiB..64 MiB)."""
    raw = os.environ.get("YTDLP_HTTP_CHUNK_SIZE")
    try:
        val = int(raw) if raw not in (None, "") else 10 * 1024 * 1024
    except (TypeError, ValueError):
        val = 10 * 1024 * 1024
    return max(1 << 20, min(64 << 20, val))


def effective_range_connections(requested: Any = None, *, url: str = "") -> int:
    """Bound parallel HTTP byte-range connections to [1, 8] scaled to RAM headroom and host policy."""
    policy = media_registry.get_host_policy(url) if url else None
    env_raw = os.environ.get("YTDLP_RANGE_CONNECTIONS")
    if requested is not None:
        raw = requested
    elif env_raw not in (None, ""):
        raw = env_raw
    elif policy is not None:
        raw = policy.range_connections
    else:
        raw = 4
    try:
        target = int(raw) if raw not in (None, "") else 4
    except (TypeError, ValueError):
        target = 4
    target = max(1, min(8, target))
    if policy is not None:
        target = min(target, policy.range_connections)
    return min(target, effective_concurrent_fragments(target))


def effective_range_threshold_bytes() -> int:
    """Minimum file size before enabling parallel HTTP byte-range downloads (default 8 MiB)."""
    raw = os.environ.get("YTDLP_RANGE_THRESHOLD_BYTES")
    try:
        val = int(raw) if raw not in (None, "") else 8 * 1024 * 1024
    except (TypeError, ValueError):
        val = 8 * 1024 * 1024
    return max(1 << 20, min(256 << 20, val))


def _configured_cookie_path() -> str:
    return (
        os.environ.get("YTDLP_COOKIES_FILE")
        or getattr(conf, "YTDLP_COOKIES_FILE", "")
        or ""
    ).strip()


def _resolve_cookie_file(raw_cookies: str) -> str | None:
    if raw_cookies:
        p = Path(raw_cookies)
        try:
            if p.is_file() and os.access(p, os.R_OK):
                return str(p.absolute())
        except OSError:
            pass
    return None


def source_access_status() -> dict[str, Any]:
    """Owner-only, read-only diagnostic; never return credential paths or contents."""
    raw = _configured_cookie_path()
    if not raw:
        status = "not_configured"
    elif _resolve_cookie_file(raw):
        status = "readable"
    else:
        status = "unavailable"
    try:
        from bot.utils.source_session_manager import is_authorized_mode_enabled

        auth_enabled = bool(is_authorized_mode_enabled())
    except Exception:
        auth_enabled = False
    return {
        "legacy_cookie_file": status,
        "web_login_supported": False,
        "authorized_mode_enabled": auth_enabled,
        "public_sources_only": not auth_enabled,
    }


_FORBIDDEN_EXTRA_HEADERS = frozenset(
    {
        "host",
        "cookie",
        "cookie2",
        "authorization",
        "proxy-authorization",
        "proxy-connection",
        "content-length",
        "transfer-encoding",
        "connection",
        "upgrade",
        "keep-alive",
        "te",
        "trailer",
        "ytdl-socks-proxy",
    }
)


def _resolve_cookies_and_headers(*, authorized_mode: bool = False) -> tuple[str | None, dict[str, str]]:
    if authorized_mode:
        # Never read global cookie files or ambient headers in source-authorized mode.
        return None, {}
    cookies_file = _resolve_cookie_file(_configured_cookie_path())

    headers: dict[str, str] = {}
    raw_ua = (
        os.environ.get("YTDLP_USER_AGENT")
        or getattr(conf, "YTDLP_USER_AGENT", "")
        or ""
    ).strip()
    if raw_ua and "\r" not in raw_ua and "\n" not in raw_ua:
        headers["User-Agent"] = raw_ua
    raw_ref = (
        os.environ.get("YTDLP_REFERER")
        or getattr(conf, "YTDLP_REFERER", "")
        or ""
    ).strip()
    if raw_ref and "\r" not in raw_ref and "\n" not in raw_ref:
        headers["Referer"] = raw_ref
    raw_extra = (os.environ.get("YTDLP_EXTRA_HEADERS") or "").strip()
    if raw_extra:
        try:
            parsed = json.loads(raw_extra)
            if isinstance(parsed, dict):
                for k, v in parsed.items():
                    ks, vs = str(k).strip(), str(v).strip()
                    if (
                        ks
                        and ":" not in ks
                        and ks.lower() not in _FORBIDDEN_EXTRA_HEADERS
                        and "\r" not in ks
                        and "\n" not in ks
                        and "\r" not in vs
                        and "\n" not in vs
                    ):
                        headers[ks] = vs
        except (TypeError, ValueError):
            pass
    return cookies_file, headers


async def _guard(folder: str | Path, reserve: int) -> None:
    if (await asyncio.to_thread(shutil.disk_usage, folder)).free <= reserve + (1 << 20):
        from bot.utils.webhook_utils import emit

        emit("disk_guard")
        raise RuntimeError("Insufficient disk space for yt-dlp")


_WORKER_LINE_LIMIT = 4 * 1024 * 1024


async def _readline_bounded(stream, *, max_bytes: int = _WORKER_LINE_LIMIT) -> bytes:
    """Read one newline-terminated line safely even when payload exceeds asyncio's 64 KiB default limit."""
    buf = bytearray()
    while True:
        try:
            chunk = await stream.readuntil(b"\n")
            buf.extend(chunk)
            if len(buf) > max_bytes:
                raise ValueError("yt-dlp worker message exceeded maximum size")
            return bytes(buf)
        except asyncio.IncompleteReadError as exc:
            buf.extend(exc.partial)
            if len(buf) > max_bytes:
                raise ValueError("yt-dlp worker message exceeded maximum size") from None
            return bytes(buf)
        except asyncio.LimitOverrunError as exc:
            consumed = await stream.readexactly(exc.consumed)
            buf.extend(consumed)
            if len(buf) > max_bytes:
                raise ValueError("yt-dlp worker message exceeded maximum size") from None


async def _drain_stderr(stream, *, tail_limit: int = 8192) -> bytes:
    """Drain subprocess stderr continuously into a bounded tail buffer to prevent pipe deadlocks."""
    if stream is None:
        return b""
    tail = bytearray()
    while chunk := await stream.read(4096):
        tail.extend(chunk)
        if len(tail) > tail_limit:
            del tail[:-tail_limit]
    return bytes(tail)


_WORKER_ERROR_CODES = frozenset({"auth", "disk", "failed", "height", "live", "unsupported"})
_AUTHORIZED_ERROR_CODES = frozenset(
    {
        "auth",
        "auth_blocked",
        "authorization_required",
        "disk",
        "failed",
        "height",
        "live",
        "origin_mismatch",
        "session_expired",
        "session_revoked",
        "unauthorized_source",
        "unsupported",
    }
)


def _log_worker_failure(
    operation: str,
    rc: int,
    error_box: dict[str, Any],
    *,
    authorized_mode: bool = False,
    origin: str = "",
    stage: str = "",
    retry_decision: str = "none",
    elapsed_ms: float | None = None,
) -> dict[str, str]:
    from bot.utils.download_errors import (
        clean_http_status,
        opaque_origin_id,
        sanitize_elapsed_ms,
        sanitize_exc_class,
        sanitize_phase,
        sanitize_retry_decision,
        sanitize_stage,
    )

    eff_stage = sanitize_stage(stage or error_box.get("stage")) or "unknown"
    eff_retry = sanitize_retry_decision(retry_decision) or "none"
    eff_ms = sanitize_elapsed_ms(elapsed_ms if elapsed_ms is not None else error_box.get("elapsed_ms"))
    ms_label = f"{eff_ms:.0f}" if eff_ms is not None else "none"
    oid = opaque_origin_id(origin)
    if authorized_mode:
        code = error_box.get("code")
        if not isinstance(code, str) or code not in _AUTHORIZED_ERROR_CODES:
            code = "failed"
        LOGS.error(
            "[ytdlp] %s authorized worker failed rc=%s code=%s origin_id=%s stage=%s retry_decision=%s elapsed_ms=%s",
            operation,
            rc,
            code,
            oid,
            eff_stage,
            eff_retry,
            ms_label,
        )
        return {"category": code, "summary": code}
    # Classify only real worker evidence; injecting generic remediation text
    # such as "height cap" before classification produces a false root cause.
    # Only fixed enums, nullable HTTP status, sanitized extractor/phase/exc_class,
    # canonical public origin (never URL/query/credentials/filename), stage, retry
    # decision, and elapsed timing enter logs.
    raw_status = clean_http_status(error_box.get("http_status"))
    classified = media_registry.classify_media_error(
        str(error_box.get("message") or ""),
        str(error_box.get("detail") or ""),
        str(error_box.get("code") or ""),
        http_status=raw_status,
        evidence_hint=str(error_box.get("evidence_hint") or ""),
    )
    code = error_box.get("code")
    if not isinstance(code, str) or code not in _WORKER_ERROR_CODES:
        code = "unknown"
    ext_label = _sanitize_extractor_label(error_box.get("extractor")) or "unknown"
    eff_phase = sanitize_phase(error_box.get("phase")) or "none"
    eff_exc = sanitize_exc_class(error_box.get("exc_class")) or "none"
    pub_origin = "unknown"
    if origin:
        parsed_o = urlsplit(str(origin))
        if parsed_o.scheme.lower() in ("http", "https") and parsed_o.hostname:
            pub_origin = f"{parsed_o.scheme.lower()}://{parsed_o.hostname.lower().removeprefix('www.')}"
        else:
            pub_origin = _sanitize_extractor_label(origin) or "unknown"
    LOGS.error(
        "[ytdlp] %s worker failed rc=%s code=%s category=%s evidence=%s http_status=%s "
        "extractor=%s origin=%s origin_id=%s stage=%s phase=%s exc_class=%s retry_decision=%s elapsed_ms=%s",
        operation,
        rc,
        code,
        classified["category"],
        classified.get("evidence_code") or "unclassified",
        str(raw_status) if raw_status is not None else "none",
        ext_label,
        pub_origin,
        oid,
        eff_stage,
        eff_phase,
        eff_exc,
        eff_retry,
        ms_label,
    )
    return classified


def _sanitize_extractor_label(raw: Any) -> str:
    text = str(raw or "").strip().lower()
    if not text or "://" in text or "?" in text or "&" in text or "/" in text or "@" in text or "=" in text:
        return ""
    return text[:48]


def _sanitize_stage_timings(raw: Any) -> dict[str, float]:
    if not isinstance(raw, dict):
        return {}
    from bot.utils.download_errors import sanitize_elapsed_ms

    out: dict[str, float] = {}
    for key in ("preflight_ms", "resolve_ms", "download_ms", "merge_ms", "verify_ms"):
        val = sanitize_elapsed_ms(raw.get(key))
        if val is not None:
            out[key] = val
    return out


def _public_worker_error(
    classified: dict[str, str],
    error_box: dict[str, Any],
    *,
    stage: str = "",
    elapsed_ms: float | None = None,
    retry_decision: str = "",
) -> RuntimeError:
    """Carry logged typed source evidence without losing status/retry headers."""
    from bot.utils.download_errors import (
        sanitize_elapsed_ms,
        sanitize_exc_class,
        sanitize_phase,
        sanitize_retry_decision,
        sanitize_stage,
    )

    review = (
        classified["category"] in ("failed", "unclassified", "source_review", "extractor_no_formats")
        and is_explicit_source_review_evidence(classified.get("evidence_code"), error_box.get("http_status"))
    )
    if classified["category"] in REPORTED_SOURCE_ACCESS_CATEGORIES:
        error_type = ReportedSourceAccessFailure
    elif review:
        error_type = ReportedSourceReviewFailure
    else:
        error_type = RuntimeError
    # Keep the classifier's fixed source-review summary; only genuinely
    # unclassified failures receive the generic fallback text.
    error = error_type(
        classified["summary"] if classified["category"] != "failed" or review
        else "yt-dlp failed to fetch media. Check the URL, access requirements, and available space."
    )
    error.error_category = classified["category"]
    evidence_code = classified.get("evidence_code")
    if isinstance(evidence_code, str) and evidence_code:
        error.evidence_code = evidence_code
    status = error_box.get("http_status")
    clean_status = status if type(status) is int and 100 <= status <= 599 else None
    error.status = clean_status
    if clean_status is not None:
        error.http_status = clean_status
    ra_hdr = error_box.get("retry_after")
    if ra_hdr not in (None, ""):
        error.headers = {"Retry-After": str(ra_hdr)}
    ext_label = _sanitize_extractor_label(error_box.get("extractor"))
    if ext_label:
        error.extractor = ext_label
    timings = _sanitize_stage_timings(error_box.get("stage_timings"))
    if timings:
        error.stage_timings = timings
    eff_stage = sanitize_stage(stage or error_box.get("stage"))
    if eff_stage:
        error.stage = eff_stage
    eff_phase = sanitize_phase(error_box.get("phase"))
    if eff_phase:
        error.phase = eff_phase
    eff_exc = sanitize_exc_class(error_box.get("exc_class"))
    if eff_exc:
        error.exc_class = eff_exc
    eff_ms = sanitize_elapsed_ms(elapsed_ms if elapsed_ms is not None else error_box.get("elapsed_ms"))
    if eff_ms is not None:
        error.elapsed_ms = eff_ms
    eff_retry = sanitize_retry_decision(retry_decision)
    if eff_retry:
        error.retry_decision = eff_retry
    try:
        import yt_dlp.version

        error.ytdlp_version = str(yt_dlp.version.__version__)
    except Exception:
        error.ytdlp_version = ""
    return error


async def _authorize(
    proc,
    *,
    on_progress: Callable[[dict[str, Any]], Any] | None = None,
    on_result: Callable[[dict[str, Any]], Any] | None = None,
    on_error: Callable[[dict[str, Any]], Any] | None = None,
    auth_check: Callable[[], str | None] | None = None,
) -> int:
    """Authorize worker URL/TCP requests and dispatch structured progress/result messages."""
    while line := await _readline_bounded(proc.stdout):
        msg = json.loads(line)
        if isinstance(msg, str):
            if auth_check is not None:
                deny_code = auth_check()
                if deny_code is not None:
                    proc.stdin.write(b"deny\n")
                    await proc.stdin.drain()
                    raise PermissionError(deny_code)
            await resolve_and_validate_public_http_url(msg, fail_closed_on_dns_error=True)
            proc.stdin.write(b"ok\n")
            await proc.stdin.drain()
            continue
        if not isinstance(msg, dict):
            raise ValueError("Invalid message from yt-dlp worker")  # noqa: TRY004
        mtype = msg.get("type")
        if mtype == "auth":
            if auth_check is not None:
                deny_code = auth_check()
                if deny_code is not None:
                    proc.stdin.write(b"deny\n")
                    await proc.stdin.drain()
                    raise PermissionError(deny_code)
            await resolve_and_validate_public_http_url(
                msg.get("url"), fail_closed_on_dns_error=True
            )
            proc.stdin.write(b"ok\n")
            await proc.stdin.drain()
        elif mtype in ("progress", "items"):
            if on_progress is not None:
                res = on_progress(msg)
                if asyncio.iscoroutine(res):
                    await res
        elif mtype == "result":
            if on_result is not None:
                on_result(msg)
        elif mtype == "error":
            if on_error is not None:
                on_error(msg)
        else:
            raise ValueError(f"Unknown message type from yt-dlp worker: {mtype!r}")
    return await proc.wait()


def _sanitize_extracted_items(raw_items: list[Any]) -> list[dict[str, Any]]:
    cleaned: list[dict[str, Any]] = []
    for raw in raw_items:
        if not isinstance(raw, dict):
            continue
        item_url = _normalize_url_scheme(str(raw.get("url") or "").strip())
        if not item_url:
            continue
        try:
            validated_url = validate_public_http_url(item_url)
        except (ValueError, APIError):
            continue
        norm_url = normalize_media_url(validated_url)
        dur = raw.get("duration")
        if isinstance(dur, bool) or not isinstance(dur, (int, float)) or not math.isfinite(dur) or dur <= 0:
            dur_val = None
        else:
            dur_val = float(dur)
        extractor = str(raw.get("extractor") or "").strip()[:80]
        vid = str(raw.get("id") or "").strip()[:120]
        entry: dict[str, Any] = {
            "url": validated_url,
            "canonical_url": norm_url,
            "id": vid,
            "extractor": extractor,
            "title": str(raw.get("title") or vid or "Untitled").strip()[:200],
            "duration": dur_val,
            "uploader": str(raw.get("uploader") or "").strip()[:120],
        }
        entry["canonical_id"] = canonical_item_id(entry)
        cleaned.append(entry)
    return cleaned


def _collect_worker_site_paths(folder: str) -> list[str]:
    """Collect existing absolute site-packages paths excluding the untrusted download folder."""
    folder_real = os.path.realpath(folder)
    candidates: list[str] = []
    try:
        candidates.extend(site.getsitepackages())
    except (AttributeError, OSError):
        pass
    try:
        spec = importlib.util.find_spec("yt_dlp")
    except (ImportError, ValueError, AttributeError):
        spec = None
    if spec is not None:
        locs = getattr(spec, "submodule_search_locations", None)
        if locs:
            for loc in locs:
                if isinstance(loc, str) and loc:
                    candidates.append(str(Path(loc).parent))
        else:
            origin = getattr(spec, "origin", None)
            if isinstance(origin, str) and origin not in ("", "built-in", "frozen"):
                candidates.append(str(Path(origin).parent))

    out: list[str] = []
    seen_real: set[str] = set()
    for raw in candidates:
        if not isinstance(raw, str) or not raw.strip() or not os.path.isabs(raw):
            continue
        if not os.path.isdir(raw):
            continue
        real = os.path.realpath(raw)
        if real == folder_real or real.startswith(folder_real + os.sep):
            continue
        if real in seen_real:
            continue
        seen_real.add(real)
        out.append(raw)
    return out


async def _spawn_worker(
    folder: str,
    payload: dict[str, Any],
    *,
    authorized_payload: dict[str, Any] | None = None,
):
    worker_payload = dict(payload)
    if authorized_payload is not None:
        # Never inherit global cookie files or headers alongside an exact-origin profile.
        worker_payload.pop("cookies_file", None)
        worker_payload.pop("headers", None)
        worker_payload["source_cover"] = False
        worker_payload["authorized_source_profile"] = authorized_payload
    if "extra_sys_path" not in worker_payload:
        worker_payload["extra_sys_path"] = _collect_worker_site_paths(folder)
    popen_kw = {"start_new_session": True} if os.name != "nt" else {}
    proc = await spawn_child(asyncio.create_subprocess_exec,
        sys.executable,
        "-I",
        str(Path(__file__).with_name("ytdlp_worker.py").absolute()),
        cwd=folder,
        env={"PATH": os.defpath, "HOME": folder},
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        limit=_WORKER_LINE_LIMIT,
        **popen_kw,
    )
    try:
        raw_line = (json.dumps(worker_payload) + "\n").encode()
        worker_payload.pop("authorized_source_profile", None)
        proc.stdin.write(raw_line)
        del raw_line
        await proc.stdin.drain()
    except BaseException:
        worker_payload.pop("authorized_source_profile", None)
        _terminate_proc_group(proc)
        stdin = getattr(proc, "stdin", None)
        if stdin is not None:
            with contextlib.suppress(OSError, ValueError):
                stdin.close()
        await reap_child(proc, drain=True, stopped=True)
        raise
    return proc


def _terminate_proc_group(proc) -> None:
    if proc is None or proc.returncode is not None:
        return
    try:
        pid = getattr(proc, "pid", None)
        if os.name != "nt" and isinstance(pid, int) and pid > 1:
            pgid = os.getpgid(pid)
            if pgid > 1 and pgid != os.getpgrp():
                os.killpg(pgid, signal.SIGKILL)
                return
    except (ProcessLookupError, OSError, PermissionError):
        pass
    try:
        proc.kill()
    except (ProcessLookupError, OSError):
        pass


async def _cleanup_worker(
    proc,
    reader,
    stderr_task: asyncio.Task[bytes] | None = None,
) -> None:
    # The protocol reader consumes only one line. Replace it with pipe drains
    # before waiting so a worker cannot block on more protocol output.
    tasks = [task for task in (reader, stderr_task) if task is not None]
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    if proc is not None:
        with contextlib.suppress(OSError, AttributeError):
            proc.stdin.close()
        if proc.returncode is None:
            await reap_child(proc, drain=True)
        else:
            await asyncio.wait_for(proc.wait(), timeout=2.0)


async def _shielded_cleanup_worker(
    proc,
    reader,
    stderr_task: asyncio.Task[bytes] | None = None,
) -> None:
    """Shield cleanup against task cancellation so child process groups are always reaped."""
    cleanup_task = asyncio.create_task(_cleanup_worker(proc, reader, stderr_task))
    result = asyncio.gather(cleanup_task, return_exceptions=True)
    cancelled = False
    while not result.done():
        try:
            await asyncio.shield(result)
        except asyncio.CancelledError:
            cancelled = True
    if cancelled:
        raise asyncio.CancelledError
    error, = result.result()
    if isinstance(error, BaseException):
        raise error


async def extract_collection(
    url: str,
    *,
    max_items: int | str | None = None,
    start: int | None = None,
    end: int | None = None,
    order: str = "as-listed",
    cancelled: Callable[[], bool] = lambda: False,
    timeout: float | None = None,
    authorized_session: Any = None,
) -> dict[str, Any]:
    """Extract lightweight flat metadata for a single video, playlist, or profile URL.

    Never downloads media bytes. Runs inside the SSRF-guarded isolated worker process.
    """
    clean_url = _normalize_url_scheme(
        await resolve_and_validate_public_http_url(
            url, fail_closed_on_dns_error=True
        )
    )
    if not await asyncio.to_thread(importlib.util.find_spec, "yt_dlp"):
        raise ValueError(
            "yt-dlp is not installed. Install the optional yt-dlp package to use -yt."
        )
    if max_items is None or (
        isinstance(max_items, str) and max_items.strip().lower() in ("", "all")
    ):
        max_items = DEFAULT_MAX_PLAYLIST_ITEMS
    if isinstance(max_items, bool) or not 1 <= int(max_items) <= MAX_PLAYLIST_ITEMS_LIMIT:
        raise ValueError(f"Item limit must be between 1 and {MAX_PLAYLIST_ITEMS_LIMIT}")
    max_items = int(max_items)

    if timeout is None:
        timeout = max(120.0, min(600.0, 120.0 + max_items * 0.12))

    if start is not None:
        if isinstance(start, bool) or int(start) < 1:
            raise ValueError("Start index must be >= 1")
        start = int(start)
    if end is not None:
        if isinstance(end, bool) or int(end) < 1:
            raise ValueError("End index must be >= 1")
        end = int(end)
    if start is not None and end is not None and end < start:
        raise ValueError("End index must be >= start index")

    norm_order = str(order or "as-listed").strip().lower()
    if norm_order not in VALID_ORDERS:
        raise ValueError("Order must be one of: as-listed, newest, oldest")

    auth_mode = authorized_session is not None
    authorized_payload: dict[str, Any] | None = None
    if auth_mode:
        authorized_payload = authorized_session.export_for_worker(clean_url)

    def _auth_check() -> str | None:
        if not auth_mode:
            return None
        if authorized_session.is_revoked():
            return "session_revoked"
        if not authorized_session.is_live():
            return "session_expired"
        return None

    reserve = max(0, int(float(conf.DISK_MIN_FREE_GB or 0) * (1 << 30)))
    async with temporary_directory(prefix=".yt-ext-") as folder:
        cookies_file, headers = (None, {}) if auth_mode else _resolve_cookies_and_headers()
        result_box: dict[str, Any] = {}
        item_batches: list[Any] = []
        error_box: dict[str, Any] = {}
        proc = reader = stderr_task = None

        def receive_progress(message):
            if message.get("type") != "items":
                return
            batch = message.get("items")
            if not isinstance(batch, list) or len(batch) > 500 or len(item_batches) + len(batch) > max_items:
                raise ValueError("Invalid collection batch from worker")
            item_batches.extend(batch)

        try:
            payload: dict[str, Any] = {
                "mode": "extract",
                "url": clean_url,
                "max_items": max_items,
                "start": start,
                "end": end,
                "order": norm_order,
                "reserve": reserve,
            }
            if cookies_file:
                payload["cookies_file"] = cookies_file
            if headers:
                payload["headers"] = headers
            if auth_mode:
                proc = await _spawn_worker(
                    folder, payload, authorized_payload=authorized_payload
                )
            else:
                proc = await _spawn_worker(folder, payload)
            authorized_payload = None
            if auth_mode and not authorized_session.bind_proc(proc, _terminate_proc_group):
                raise RuntimeError("session_revoked")
            stderr_task = asyncio.create_task(_drain_stderr(getattr(proc, "stderr", None)))
            auth_kw = {"auth_check": _auth_check} if auth_mode else {}
            reader = asyncio.create_task(
                _authorize(
                    proc,
                    on_progress=receive_progress,
                    on_result=lambda m: result_box.update(m),
                    on_error=lambda m: error_box.update(m),
                    **auth_kw,
                )
            )
            async with asyncio.timeout(timeout):
                while not reader.done():
                    if cancelled():
                        raise asyncio.CancelledError
                    if auth_mode:
                        deny_code = _auth_check()
                        if deny_code is not None:
                            _terminate_proc_group(proc)
                            raise RuntimeError(deny_code)
                    await asyncio.wait({reader}, timeout=0.25)
                rc = await reader
            if rc:
                err_code = error_box.get("code")
                if (
                    not auth_mode
                    and err_code == "unsupported"
                    and _fallback_extractor is not None
                    and has_gallery_dl()
                ):
                    _log_worker_failure("extract", rc, error_box)
                    return await _fallback_extractor(
                        clean_url,
                        max_items=max_items,
                        start=start,
                        end=end,
                        order=norm_order,
                        cancelled=cancelled,
                    )
                classified = (
                    _log_worker_failure(
                        "extract",
                        rc,
                        error_box,
                        authorized_mode=True,
                        origin=clean_url,
                        stage="resolve",
                        retry_decision="park_auth_policy",
                    )
                    if auth_mode
                    else _log_worker_failure(
                        "extract",
                        rc,
                        error_box,
                        origin=clean_url,
                        stage="resolve",
                        retry_decision="none",
                    )
                )
                if auth_mode:
                    raise RuntimeError(classified["category"])
                raise _public_worker_error(classified, error_box, stage="resolve")
            tail_items = result_box.get("items")
            if tail_items is not None:
                if not isinstance(tail_items, (list, tuple)) or len(item_batches) + len(tail_items) > max_items:
                    raise ValueError("Invalid collection batch from worker")
                item_batches.extend(tail_items)
            items = _sanitize_extracted_items(item_batches)
            if not items:
                raise RuntimeError("failed" if auth_mode else "No playable public video URLs found at this link.")
            kind = str(result_box.get("kind") or ("playlist" if len(items) > 1 else "single"))
            if kind not in ("single", "playlist", "profile"):
                kind = "playlist" if len(items) > 1 else "single"
            return {
                "kind": kind,
                "title": "" if auth_mode else str(result_box.get("title") or "").strip()[:200],
                "uploader": "" if auth_mode else str(result_box.get("uploader") or "").strip()[:120],
                "extractor": "" if auth_mode else str(result_box.get("extractor") or "").strip()[:80],
                "url": "" if auth_mode else normalize_media_url(clean_url),
                "total_discovered": int(result_box.get("total_discovered") or len(items)),
                "selected": len(items),
                "truncated": bool(result_box.get("truncated", False)),
                "remaining": None if auth_mode else result_box.get("remaining"),
                "items": [] if auth_mode else items,
            }
        finally:
            if auth_mode:
                authorized_session.unbind_proc(proc)
            authorized_payload = None
            await _shielded_cleanup_worker(proc, reader, stderr_task)


def _safe_child_path(folder: Path, rel_path: str) -> Path:
    root = folder.resolve()
    candidate = (root / rel_path).resolve()
    if candidate == root or not candidate.is_relative_to(root):
        raise RuntimeError("Worker emitted unsafe media path")
    if not candidate.is_file():
        raise RuntimeError("Worker output file is missing")
    return candidate


def _build_merge_argv(stream_entries: list[tuple[Path, dict[str, Any]]], output_path: Path) -> list[str]:
    argv: list[str] = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y"]
    for path, _ in stream_entries:
        argv.extend(["-i", str(path)])
    has_explicit_video = any(
        str(meta.get("vcodec") or "").lower() not in ("", "none") for _, meta in stream_entries
    )
    has_explicit_audio = any(
        str(meta.get("acodec") or "").lower() not in ("", "none") for _, meta in stream_entries
    )
    mapped_implicit_video = False
    mapped_implicit_audio = False
    audio_out_idx = 0
    bsf_args: list[str] = []
    if has_explicit_video or has_explicit_audio:
        for idx, (path, meta) in enumerate(stream_entries):
            vcodec = str(meta.get("vcodec") or "").lower()
            acodec = str(meta.get("acodec") or "").lower()
            proto = str(meta.get("protocol") or "").lower()
            ext = str(meta.get("ext") or "").lower()
            mapped_video_here = False
            if vcodec not in ("", "none"):
                argv.extend(["-map", f"{idx}:v:0"])
                mapped_video_here = True
            elif (
                not has_explicit_video
                and not mapped_implicit_video
                and vcodec == ""
                and acodec in ("", "none")
            ):
                argv.extend(["-map", f"{idx}:v:0"])
                mapped_implicit_video = True
                mapped_video_here = True
            if acodec not in ("", "none"):
                argv.extend(["-map", f"{idx}:a:0"])
                is_adts = (
                    proto.startswith("m3u8")
                    or ext in ("ts", "aac")
                    or str(path).lower().endswith((".ts", ".aac"))
                )
                if is_adts and acodec.startswith(("aac", "mp4a")):
                    bsf_args.extend([f"-bsf:a:{audio_out_idx}", "aac_adtstoasc"])
                audio_out_idx += 1
            elif (
                not has_explicit_audio
                and not mapped_implicit_audio
                and not mapped_video_here
                and acodec == ""
                and vcodec in ("", "none")
            ):
                argv.extend(["-map", f"{idx}:a:0"])
                mapped_implicit_audio = True
                audio_out_idx += 1
    else:
        argv.extend(["-map", "0:v:0", "-map", "1:a:0?"])
    argv.extend(["-c", "copy", *bsf_args, str(output_path)])
    try:
        from bot.workers.encoders.encode import apply_ffmpeg_nice_args

        argv = apply_ffmpeg_nice_args(argv)
    except (ImportError, OSError, RuntimeError):
        return argv
    return argv


async def _merge_streams(
    files: list[dict[str, Any]],
    folder: Path,
    *,
    reserve: int,
    cancelled: Callable[[], bool] = lambda: False,
    auth_mode: bool = False,
) -> Path:
    """Losslessly mux separate video+audio files in the parent process under disk & cancel guards."""
    stream_entries: list[tuple[Path, dict[str, Any]]] = []
    total_size = 0
    for item in files:
        p = _safe_child_path(folder, str(item.get("path") or ""))
        size = (await asyncio.to_thread(p.stat)).st_size
        if size <= 0:
            raise RuntimeError("Empty stream downloaded by yt-dlp")
        total_size += size
        stream_entries.append((p, item))

    free_bytes = (await asyncio.to_thread(shutil.disk_usage, folder)).free
    if free_bytes <= reserve + max(1 << 20, total_size):
        from bot.utils.webhook_utils import emit

        emit("disk_guard")
        raise RuntimeError("Insufficient disk space to merge streams")

    merged = folder / "merged.mkv"
    argv = _build_merge_argv(stream_entries, merged)
    popen_kw = {"start_new_session": True} if os.name != "nt" else {}
    proc = await spawn_child(asyncio.create_subprocess_exec,
        *argv,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
        **popen_kw,
    )
    stderr_task = asyncio.create_task(_drain_stderr(proc.stderr))
    try:
        async with asyncio.timeout(600):
            while proc.returncode is None:
                if cancelled():
                    raise asyncio.CancelledError
                await _guard(folder, reserve)
                try:
                    await asyncio.wait_for(proc.wait(), timeout=0.25)
                except TimeoutError:
                    continue
        if proc.returncode:
            stderr_tail = ""
            if not auth_mode:
                try:
                    raw_tail = await asyncio.wait_for(stderr_task, timeout=1.0)
                    stderr_tail = " ".join(
                        raw_tail.decode("utf-8", errors="replace").split()
                    )[-240:].strip()
                except (TimeoutError, asyncio.CancelledError, OSError):
                    stderr_tail = ""
            if stderr_tail:
                raise RuntimeError(
                    f"Failed to merge downloaded video and audio streams: {stderr_tail}"
                )
            raise RuntimeError("Failed to merge downloaded video and audio streams")
        if not (await asyncio.to_thread(merged.stat)).st_size:
            raise RuntimeError("Merged media file is empty")
        return merged
    except BaseException:
        await reap_child(proc, readers=(stderr_task,))
        raise
    finally:
        if not stderr_task.done():
            stderr_task.cancel()
        await asyncio.gather(stderr_task, return_exceptions=True)


def effective_video_short_edge(profile: dict[str, Any]) -> int:
    """Return portrait-aware short-edge dimension (`min(w, h)` when both known, else `height`)."""
    raw_w = profile.get("width") or 0
    raw_h = profile.get("height") or 0
    try:
        w = int(raw_w) if not isinstance(raw_w, bool) else 0
    except (TypeError, ValueError):
        w = 0
    try:
        h = int(raw_h) if not isinstance(raw_h, bool) else 0
    except (TypeError, ValueError):
        h = 0
    if w > 0 and h > 0:
        return min(w, h)
    return h


def _is_retryable_token_error(error_box: dict[str, Any]) -> bool:
    code = str(error_box.get("code") or "").lower()
    if code in ("auth", "disk", "live", "height", "unsupported"):
        return False
    hint = str(error_box.get("evidence_hint") or "").strip().lower()
    stage = str(error_box.get("stage") or "").strip().lower()
    if hint in ("http_403_challenge", "http_403_nosuchkey", "http_403_session_expired"):
        return False
    if hint == "http_403_signed_url_expired":
        return stage == "download" and error_box.get("http_status") == 403
    if error_box.get("http_status") == 403:
        return False  # never refresh a denied request based on ambiguous wording alone
    detail = f"{error_box.get('message') or ''} {error_box.get('detail') or ''}".lower()
    if any(
        blk in detail
        for blk in (
            "geo",
            "cookie",
            "password",
            "login",
            "sign in",
            "private",
            "cloudflare",
            "just a moment",
            "captcha",
            "auth token",
            "authentication token",
            "session token",
            "access token",
            "bearer token",
            "oauth token",
            "csrf token",
            "xsrf token",
            "api key",
            "session expired",
            "session has expired",
            "auth expired",
            "authorization expired",
        )
    ):
        return False
    return any(
        tok in detail
        for tok in (
            "token expired",
            "expired token",
            "token has expired",
            "token is expired",
            "signature expired",
            "expired signature",
            "signature has expired",
            "presigned url expired",
            "url expired",
            "url has expired",
            "link expired",
            "link has expired",
            "request has expired",
            "x-amz-expires",
            "access denied: expired",
        )
    )


_MIN_FIRST_BYTE_STALL_TIMEOUT_S = 60.0


def _file_starts_with_html(path: Path) -> bool:
    try:
        with open(path, "rb") as fh:
            head = fh.read(512)
    except OSError:
        return False
    return media_registry.looks_like_html_or_error_page(head)


def _file_starts_with_image(path: Path) -> bool:
    try:
        with open(path, "rb") as fh:
            head = fh.read(512)
    except OSError:
        return False
    return media_registry.looks_like_image_magic(head)


_progress_clock = time.monotonic


async def download(
    url: str,
    target: str | Path,
    height: Any = None,
    *,
    cancelled: Callable[[], bool] = lambda: False,
    on_progress: Callable[[dict[str, Any]], Any] | None = None,
    concurrent_fragments: int | None = None,
    range_connections: int | None = None,
    stall_timeout: float | None = None,
    public_mirror: bool = False,
    on_meta: Callable[[dict[str, Any]], Any] | None = None,
    source_cover: bool = False,
    authorized_session: Any = None,
) -> str:
    """Download a single video via the isolated SSRF-guarded worker and merge streams in parent."""
    preflight_t0 = _progress_clock()
    url, quality = await validate(url, height)
    target = Path(target).absolute()
    reserve = max(0, int(float(conf.DISK_MIN_FREE_GB or 0) * (1 << 30)))
    await asyncio.to_thread(target.parent.mkdir, parents=True, exist_ok=True)
    await _guard(target.parent, reserve)
    auth_mode = authorized_session is not None
    if auth_mode and public_mirror:
        raise RuntimeError("unauthorized_source")
    authorized_payload: dict[str, Any] | None = None
    if auth_mode:
        authorized_payload = authorized_session.export_for_worker(url)
        cookies_file, headers = None, {}
        source_cover = False
        on_meta = None
    else:
        cookies_file, headers = (None, {}) if public_mirror else _resolve_cookies_and_headers()

    def _auth_check() -> str | None:
        if not auth_mode:
            return None
        if authorized_session.is_revoked():
            return "session_revoked"
        if not authorized_session.is_live():
            return "session_expired"
        return None

    policy = media_registry.get_host_policy(url)
    fragments = effective_concurrent_fragments(concurrent_fragments, url=url)
    range_conns = effective_range_connections(range_connections, url=url)
    from bot.utils.transfer_watchdog import transfer_limit
    fragments, range_conns = transfer_limit(fragments), transfer_limit(range_conns)
    if stall_timeout is None:
        raw_stall = os.environ.get("YTDLP_STALL_TIMEOUT_S")
        try:
            eff_stall = float(raw_stall) if raw_stall not in (None, "") else policy.stall_timeout_s
        except (TypeError, ValueError):
            eff_stall = policy.stall_timeout_s
    else:
        eff_stall = float(stall_timeout)
    host = "authorized-source" if auth_mode else (urlsplit(url).hostname or "").lower()
    session_state_label = "authorized" if auth_mode else "public"
    preflight_ms = max(0.0, (_progress_clock() - preflight_t0) * 1000.0)
    max_attempts = 1 if auth_mode else 2

    for attempt in range(max_attempts):
        async with temporary_directory(dir=target.parent, prefix=".yt-") as folder:
            result_box: dict[str, Any] = {}
            error_box: dict[str, Any] = {}
            proc = reader = stderr_task = None
            t0 = _progress_clock()
            attempt_started = t0
            last_byte_ts = [t0]
            max_bytes = [0]
            saw_progress = [False]

            def _wrapped_progress(msg: dict[str, Any]) -> Any:
                cur_b = msg.get("downloaded_bytes")
                if isinstance(cur_b, (int, float)) and not isinstance(cur_b, bool) and cur_b > max_bytes[0]:
                    saw_progress[0] = True
                    max_bytes[0] = cur_b
                    last_byte_ts[0] = _progress_clock()
                if on_progress is not None:
                    return on_progress(msg)
                return None

            try:
                payload: dict[str, Any] = {
                    "mode": "download",
                    "url": url,
                    "height": quality,
                    "reserve": reserve,
                    "concurrent_fragments": fragments,
                    "buffer_size": effective_buffer_size(),
                    "http_chunk_size": effective_http_chunk_size(),
                    "range_connections": range_conns,
                    "range_threshold_bytes": effective_range_threshold_bytes(),
                    "stall_timeout_s": eff_stall,
                }
                if source_cover and not auth_mode:
                    payload["source_cover"] = True
                if cookies_file and not auth_mode:
                    payload["cookies_file"] = cookies_file
                if headers and not auth_mode:
                    payload["headers"] = headers
                if auth_mode:
                    proc = await _spawn_worker(
                        folder, payload, authorized_payload=authorized_payload
                    )
                else:
                    proc = await _spawn_worker(folder, payload)
                authorized_payload = None
                if auth_mode and not authorized_session.bind_proc(proc, _terminate_proc_group):
                    raise RuntimeError("session_revoked")
                stderr_task = asyncio.create_task(_drain_stderr(getattr(proc, "stderr", None)))
                auth_kw = {"auth_check": _auth_check} if auth_mode else {}
                reader = asyncio.create_task(
                    _authorize(
                        proc,
                        on_progress=_wrapped_progress,
                        on_result=lambda m: result_box.update(m),
                        on_error=lambda m: error_box.update(m),
                        **auth_kw,
                    )
                )
                stalled = False
                stall_reason = ""
                first_byte_timeout = (
                    max(eff_stall, _MIN_FIRST_BYTE_STALL_TIMEOUT_S) if eff_stall > 0 else 0.0
                )
                max_dl_raw = os.environ.get("YTDLP_MAX_DOWNLOAD_SECONDS", "")
                try:
                    max_dl_s = max(60.0, min(86400.0, float(max_dl_raw))) if max_dl_raw else 14400.0
                except ValueError:
                    max_dl_s = 14400.0
                async with asyncio.timeout(max_dl_s):
                    while not reader.done():
                        if cancelled():
                            raise asyncio.CancelledError
                        if auth_mode:
                            deny_code = _auth_check()
                            if deny_code is not None:
                                _terminate_proc_group(proc)
                                raise RuntimeError(deny_code)
                        await _guard(folder, reserve)
                        if eff_stall > 0:
                            now = _progress_clock()
                            if saw_progress[0] and (now - last_byte_ts[0]) >= eff_stall:
                                stalled = True
                                stall_reason = f"no new data for {eff_stall:.0f}s"
                                break
                            if not saw_progress[0] and (now - attempt_started) >= first_byte_timeout:
                                stalled = True
                                stall_reason = f"no data received within {first_byte_timeout:.0f}s"
                                break
                        await asyncio.wait({reader}, timeout=min(0.25, max(0.05, eff_stall / 4.0)) if eff_stall > 0 else 0.25)
                    if stalled:
                        if not auth_mode and attempt == 0:
                            from bot.utils.host_telemetry import record_download_event

                            record_download_event(
                                host,
                                ok=False,
                                mode="yt-dlp",
                                error_category="timeout",
                                stage="backoff",
                                duration_ms=max(0.0, (_progress_clock() - t0) * 1000.0),
                                retry_reason="stall_retry",
                                session_state=session_state_label,
                            )
                            LOGS.warning("[ytdlp] download stalled host=%s (%s); retrying once", host, stall_reason)
                            continue
                        from bot.utils.host_telemetry import record_download_event

                        stall_ms = max(0.0, (_progress_clock() - t0) * 1000.0)
                        record_download_event(
                            host,
                            ok=False,
                            mode="authorized" if auth_mode else "yt-dlp",
                            error_category="timeout",
                            evidence_code="download_stalled",
                            stage="download",
                            duration_ms=stall_ms,
                            session_state=session_state_label,
                        )
                        stall_err = RuntimeError("failed" if auth_mode else f"Download stalled ({stall_reason})")
                        stall_err.error_category = "timeout"
                        stall_err.evidence_code = "download_stalled"
                        stall_err.stage = "download"
                        stall_err.phase = "stall_watchdog"
                        stall_err.exc_class = "TimeoutError"
                        stall_err.elapsed_ms = round(stall_ms, 1)
                        raise stall_err
                    rc = await reader
                    if rc:
                        attempt_ms = max(0.0, (_progress_clock() - t0) * 1000.0)
                        will_token_retry = (not auth_mode and attempt == 0 and _is_retryable_token_error(error_box))
                        err_stage_hint = str(error_box.get("stage") or "download")
                        retry_dec = "token_retry" if will_token_retry else "terminal_candidate"
                        classified = (
                            _log_worker_failure(
                                "download",
                                rc,
                                error_box,
                                authorized_mode=True,
                                origin=url,
                                stage=err_stage_hint,
                                retry_decision="park_auth_policy" if auth_mode else retry_dec,
                                elapsed_ms=attempt_ms,
                            )
                            if auth_mode
                            else _log_worker_failure(
                                "download",
                                rc,
                                error_box,
                                origin=url,
                                stage=err_stage_hint,
                                retry_decision=retry_dec,
                                elapsed_ms=attempt_ms,
                            )
                        )
                        err_ext = "" if auth_mode else _sanitize_extractor_label(error_box.get("extractor"))
                        err_status = error_box.get("http_status")
                        err_ev = classified.get("evidence_code") or ""
                        if will_token_retry:
                            from bot.utils.host_telemetry import record_download_event

                            record_download_event(
                                host,
                                ok=False,
                                mode="yt-dlp",
                                error_category=classified["category"],
                                evidence_code=err_ev,
                                extractor=err_ext,
                                http_status=err_status,
                                stage="backoff",
                                duration_ms=attempt_ms,
                                retry_reason="expired_token_retry",
                                retry_decision="token_retry",
                                session_state=session_state_label,
                            )
                            LOGS.warning("[ytdlp] expired CDN token suspected host=%s; retrying with fresh extraction", host)
                            continue
                        from bot.utils.host_telemetry import record_download_event

                        record_download_event(
                            host,
                            ok=False,
                            mode="authorized" if auth_mode else "yt-dlp",
                            error_category=classified["category"],
                            evidence_code=err_ev,
                            extractor=err_ext,
                            http_status=err_status,
                            stage=err_stage_hint,
                            duration_ms=attempt_ms,
                            retry_decision="park_auth_policy" if auth_mode else retry_dec,
                            session_state=session_state_label,
                        )
                        if auth_mode:
                            raise RuntimeError(classified["category"])
                        raise _public_worker_error(
                            classified,
                            error_box,
                            stage=err_stage_hint,
                            elapsed_ms=attempt_ms,
                            retry_decision=retry_dec,
                        )
                await _guard(folder, reserve)
                res_ext = "" if auth_mode else _sanitize_extractor_label(result_box.get("extractor"))
                worker_timings = (
                    {} if auth_mode else _sanitize_stage_timings(result_box.get("stage_timings"))
                )
                folder_path = Path(folder)
                files = list(result_box.get("files") or ())
                merge_ms = 0.0
                if len(files) >= 2:
                    merge_t0 = _progress_clock()
                    source = await _merge_streams(
                        files, folder_path, reserve=reserve, cancelled=cancelled, auth_mode=auth_mode
                    )
                    merge_ms = max(0.0, (_progress_clock() - merge_t0) * 1000.0)
                elif len(files) == 1:
                    source = _safe_child_path(folder_path, str(files[0].get("path") or ""))
                else:
                    source = folder_path / "media"
                    if not await asyncio.to_thread(source.is_file):
                        # Fallback for media.<ext> when worker exited without result event.
                        candidates = [
                            p
                            for p in await asyncio.to_thread(lambda: sorted(folder_path.glob("media*")))
                            if p.is_file() and not p.name.endswith((".part", ".ytdl"))
                        ]
                        if len(candidates) == 1:
                            source = candidates[0]
                verify_t0 = _progress_clock()

                def _make_verify_error(msg: str, *, category: str, evidence_code: str, phase: str) -> RuntimeError:
                    ver_ms = max(0.0, (_progress_clock() - verify_t0) * 1000.0)
                    err = RuntimeError(msg)
                    err.error_category = category
                    err.evidence_code = evidence_code
                    err.stage = "verify"
                    err.phase = phase
                    err.exc_class = "RuntimeError"
                    if res_ext:
                        err.extractor = res_ext
                    err.elapsed_ms = round(ver_ms, 1)
                    return err

                stat_size = (await asyncio.to_thread(source.stat)).st_size
                if not stat_size:
                    from bot.utils.host_telemetry import record_download_event

                    record_download_event(
                        host,
                        ok=False,
                        mode="authorized" if auth_mode else "yt-dlp",
                        error_category="empty_body",
                        evidence_code="empty_body",
                        extractor=res_ext,
                        stage="verify",
                        duration_ms=max(0.0, (_progress_clock() - verify_t0) * 1000.0),
                        session_state=session_state_label,
                    )
                    raise _make_verify_error(
                        "failed" if auth_mode else "Empty video from yt-dlp",
                        category="empty_body",
                        evidence_code="empty_body",
                        phase="size_check",
                    )
                if await asyncio.to_thread(_file_starts_with_html, source):
                    from bot.utils.host_telemetry import record_download_event

                    record_download_event(
                        host,
                        ok=False,
                        mode="authorized" if auth_mode else "yt-dlp",
                        error_category="non_video",
                        evidence_code="html_payload",
                        extractor=res_ext,
                        stage="verify",
                        duration_ms=max(0.0, (_progress_clock() - verify_t0) * 1000.0),
                        session_state=session_state_label,
                    )
                    raise _make_verify_error(
                        "auth_blocked"
                        if auth_mode
                        else "Server returned an HTML/challenge page instead of a playable video",
                        category="non_video",
                        evidence_code="html_payload",
                        phase="magic_check",
                    )
                if await asyncio.to_thread(_file_starts_with_image, source):
                    from bot.utils.host_telemetry import record_download_event

                    record_download_event(
                        host,
                        ok=False,
                        mode="authorized" if auth_mode else "yt-dlp",
                        error_category="non_video",
                        evidence_code="image_payload",
                        extractor=res_ext,
                        stage="verify",
                        duration_ms=max(0.0, (_progress_clock() - verify_t0) * 1000.0),
                        session_state=session_state_label,
                    )
                    raise _make_verify_error(
                        "failed"
                        if auth_mode
                        else "Server returned an image or non-video payload instead of a playable video",
                        category="non_video",
                        evidence_code="image_payload",
                        phase="magic_check",
                    )
                try:
                    profile = await inspect_local_media(source)
                except ValueError as exc:
                    classified = media_registry.classify_media_error(str(exc), "non-video")
                    from bot.utils.host_telemetry import record_download_event

                    record_download_event(
                        host,
                        ok=False,
                        mode="authorized" if auth_mode else "yt-dlp",
                        error_category=classified["category"],
                        evidence_code=classified.get("evidence_code", ""),
                        extractor=res_ext,
                        stage="verify",
                        duration_ms=max(0.0, (_progress_clock() - verify_t0) * 1000.0),
                        session_state=session_state_label,
                    )
                    raise _make_verify_error(
                        "failed" if auth_mode else classified["summary"],
                        category=classified["category"],
                        evidence_code=classified.get("evidence_code", "") or "probe_failed",
                        phase="ffprobe_check",
                    ) from exc
                actual_height = profile.get("height", 0) or 0
                effective_edge = effective_video_short_edge(profile)
                if quality == "best":
                    if actual_height <= 0:
                        raise _make_verify_error(
                            "height" if auth_mode else "Cannot verify video stream dimensions",
                            category="non_video",
                            evidence_code="missing_dimensions",
                            phase="ffprobe_check",
                        )
                elif not 0 < effective_edge <= int(quality):
                    from bot.utils.host_telemetry import record_download_event

                    record_download_event(
                        host,
                        ok=False,
                        mode="authorized" if auth_mode else "yt-dlp",
                        error_category="height_cap",
                        evidence_code="height_cap",
                        extractor=res_ext,
                        stage="verify",
                        duration_ms=max(0.0, (_progress_clock() - verify_t0) * 1000.0),
                        session_state=session_state_label,
                    )
                    raise _make_verify_error(
                        "height" if auth_mode else "Cannot verify video within the requested height cap",
                        category="height_cap",
                        evidence_code="height_cap",
                        phase="dimension_check",
                    )
                verify_ms = max(0.0, (_progress_clock() - verify_t0) * 1000.0)
                if cancelled():
                    raise asyncio.CancelledError
                await asyncio.to_thread(os.replace, source, target)
                elapsed = max(0.001, _progress_clock() - t0)
                size_mb = stat_size / (1024 * 1024)
                speed_mbs = size_mb / elapsed
                dl_mode = "authorized" if auth_mode else str(result_box.get("download_mode") or "yt-dlp")
                if on_meta is not None and not auth_mode:
                    raw_ext = ""
                    if files and isinstance(files[0], dict):
                        raw_ext = str(files[0].get("ext") or "")
                        if not raw_ext and files[0].get("path"):
                            raw_ext = os.path.splitext(str(files[0]["path"]))[1]
                    meta_payload: dict[str, Any] = {
                        "id": str(result_box.get("id") or "").strip(),
                        "extractor": str(result_box.get("extractor") or "").strip(),
                        "title": str(result_box.get("title") or "").strip(),
                        "uploader": str(result_box.get("uploader") or "").strip(),
                        "duration": result_box.get("duration"),
                        "height": int(actual_height),
                        "ext": raw_ext.lstrip(".").lower(),
                        "download_mode": dl_mode,
                    }
                    if source_cover and isinstance(result_box.get("source_cover_urls"), list):
                        meta_payload["source_cover_urls"] = [
                            url for url in result_box["source_cover_urls"][:3] if isinstance(url, str)
                        ]
                    try:
                        cb_res = on_meta(meta_payload)
                        if asyncio.iscoroutine(cb_res):
                            await cb_res
                    except Exception as meta_exc:  # noqa: BLE001
                        LOGS.debug("[ytdlp] on_meta callback failed (non-fatal): %s", meta_exc)
                from bot.utils.host_telemetry import record_download_event

                resolve_ms = worker_timings.get("resolve_ms")
                dl_ms = worker_timings.get("download_ms")
                record_download_event(
                    host,
                    ok=True,
                    speed_mbs=speed_mbs,
                    size_mb=size_mb,
                    mode=dl_mode,
                    extractor=res_ext,
                    stage="complete",
                    duration_ms=elapsed * 1000.0,
                    session_state=session_state_label,
                )
                LOGS.info(
                    "[ytdlp] download ok host=%s extractor=%s mode=%s size_mb=%.2f speed_mbs=%.2f "
                    "preflight_ms=%.0f resolve_ms=%s download_ms=%s merge_ms=%.0f verify_ms=%.0f attempt_ms=%.0f height=%d",
                    host,
                    res_ext or "unknown",
                    dl_mode,
                    size_mb,
                    speed_mbs,
                    preflight_ms,
                    f"{resolve_ms:.0f}" if resolve_ms is not None else "none",
                    f"{dl_ms:.0f}" if dl_ms is not None else "none",
                    merge_ms,
                    verify_ms,
                    elapsed * 1000.0,
                    int(actual_height),
                )
                return str(target)
            finally:
                if auth_mode:
                    authorized_session.unbind_proc(proc)
                authorized_payload = None
                await _shielded_cleanup_worker(proc, reader, stderr_task)
    raise RuntimeError("failed" if auth_mode else "yt-dlp download failed after retry")
