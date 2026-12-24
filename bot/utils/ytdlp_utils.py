"""Bounded media intake with flat collection extraction, dedup, live telemetry, and parent-side muxing.

No credentials, cookies, headers, or media URLs are ever placed on the command line.
"""

from __future__ import annotations

import asyncio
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
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from bot import LOGS
from bot.config import _bot, conf
from bot.utils.log_utils import scrub_log_secrets
from bot.utils.media_profile import inspect_local_media
from bot.web.intake import (
    resolve_and_validate_public_http_url,
    validate_public_http_url,
)
from bot.web.ops import APIError

MIN_HEIGHT = 144
MAX_HEIGHT = 4320
DEFAULT_MAX_PLAYLIST_ITEMS = 50
MAX_PLAYLIST_ITEMS_LIMIT = 2000
VALID_ORDERS = frozenset({"as-listed", "newest", "oldest"})

_TRACKING_PARAMS = frozenset(
    {
        "fbclid",
        "gclid",
        "dclid",
        "msclkid",
        "si",
        "feature",
        "pp",
        "ref",
        "ref_src",
        "from",
        "share",
        "mkt_tok",
    }
)
_COLLECTION_PATH_RE = re.compile(
    r"(?:/playlist(?:/|$)|/playlists(?:/|$)|/channel/|/channels/|/c/|/user/|/users/"
    r"|/model/|/pornstar/|/pornstars/|/profile/|/creator/|/collection/|/album/"
    r"|/@[^/]+(?:/videos|/shorts|/streams|/playlists)?/?$|/videos/?$)",
    re.IGNORECASE,
)
_COLLECTION_QUERY_KEYS = frozenset({"list", "playlist", "playlist_id", "collection"})
_BUNKR_DOMAINS = frozenset(
    {
        "bunkr.cr",
        "bunkr.si",
        "bunkr.sk",
        "bunkr.black",
        "bunkr.cat",
        "bunkr.media",
        "bunkr.red",
        "bunkr.site",
        "bunkr.ws",
        "bunkrr.su",
        "bunkr.ph",
        "bunkr.pk",
        "bunkr.ps",
        "bunkr.fi",
        "bunkr.ac",
        "bunkr.ci",
        "bunkr.ax",
        "bunkr.ru",
    }
)
_BUNKR_ALBUM_PATH_RE = re.compile(r"^/a/[A-Za-z0-9_-]+/?$")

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
    text = str(raw_url or "").strip()
    if "://" not in text:
        return text
    scheme, rest = text.split("://", 1)
    low_scheme = scheme.lower()
    if low_scheme in ("http", "https"):
        return f"{low_scheme}://{rest}"
    return text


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
    text = str(raw_url or "").strip()
    if not text:
        return ""
    parsed = urlsplit(text)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower().rstrip(".")
    if not scheme or not host:
        return text
    try:
        port = parsed.port
    except ValueError:
        port = None
    default_port = 443 if scheme == "https" else 80 if scheme == "http" else None
    host_fmt = f"[{host}]" if ":" in host else host
    netloc = f"{host_fmt}:{port}" if (port and port != default_port) else host_fmt
    path = parsed.path or "/"
    if len(path) > 1:
        path = path.rstrip("/") or "/"
    filtered_q = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=False)
        if k.lower() not in _TRACKING_PARAMS and not k.lower().startswith("utm_")
    ]
    query = urlencode(sorted(filtered_q), doseq=True)
    return urlunsplit((scheme, netloc, path, query, ""))


def dedup_url_key(raw_url: str) -> str:
    """Stable dedup key ignoring http/https and www./m. differences."""
    norm = normalize_media_url(raw_url)
    if not norm:
        return ""
    parsed = urlsplit(norm)
    host = (parsed.hostname or "").lower()
    for prefix in ("www.", "m.", "mobile."):
        if host.startswith(prefix) and len(host) > len(prefix) + 3:
            host = host[len(prefix) :]
            break
    canonical = f"{host}{parsed.path}?{parsed.query}" if parsed.query else f"{host}{parsed.path}"
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:20]
    return f"yturl:{digest}"


def canonical_item_id(entry: dict[str, Any]) -> str:
    """Build canonical extractor+ID key when available, else normalized URL hash key."""
    extractor = str(
        entry.get("extractor") or entry.get("extractor_key") or entry.get("ie_key") or ""
    ).strip().lower()
    extractor = re.sub(r"[^a-z0-9:._-]+", "_", extractor).strip("_")
    vid = str(entry.get("id") or "").strip()
    if extractor and vid:
        safe_id = re.sub(r"\s+", "_", vid)[:120]
        return f"ytdlp:{extractor}:{safe_id}"
    return dedup_url_key(str(entry.get("url") or entry.get("canonical_url") or ""))


def entry_dedup_keys(entry: dict[str, Any]) -> set[str]:
    """Return all canonical dedup identifiers representing a single video entry."""
    keys: set[str] = set()
    cid = canonical_item_id(entry)
    if cid:
        keys.add(cid)
    for url_field in ("canonical_url", "url", "yt_url"):
        raw = entry.get(url_field)
        if isinstance(raw, str) and raw.strip():
            uk = dedup_url_key(raw)
            if uk:
                keys.add(uk)
    return keys


def looks_like_collection_url(raw_url: str) -> bool:
    """Heuristic detection for playlist/channel/profile/model video-listing URLs."""
    text = str(raw_url or "").strip()
    if not text:
        return False
    parsed = urlsplit(text)
    path = parsed.path or ""
    if _COLLECTION_PATH_RE.search(path):
        return True
    host = (parsed.hostname or "").lower().removeprefix("www.")
    if host in _BUNKR_DOMAINS and _BUNKR_ALBUM_PATH_RE.match(path):
        return True
    qkeys = {k.lower() for k, _ in parse_qsl(parsed.query, keep_blank_values=False)}
    # A watch URL with ?v=...&list=... is still a playlist candidate for collection mode.
    return bool(qkeys & _COLLECTION_QUERY_KEYS)


def unique_queue_filename(
    title: str,
    existing_names: set[str],
    fallback_prefix: str = "video",
) -> str:
    """Sanitize an extracted video title into a unique .mkv filename."""
    from bot.utils.os_utils import sanitize_filename

    raw = re.sub(r"[\r\n\t]+", " ", str(title or "")).strip()
    raw = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', " ", raw)
    raw = " ".join(raw.split()).strip()
    raw = re.sub(r"\.(mkv|mp4|webm|avi|mov|m4v|ts|flv)$", "", raw, flags=re.IGNORECASE).strip()
    stem = sanitize_filename(raw, default="") if raw else ""
    if not stem:
        stem = f"{fallback_prefix}_{hashlib.sha256(str(title).encode('utf-8')).hexdigest()[:8]}"
    stem = stem[:140].strip(" ._-") or fallback_prefix
    candidate = f"{stem}.mkv"
    if candidate not in existing_names:
        return candidate
    for idx in range(2, 1000):
        alt = f"{stem[:132]}_{idx}.mkv"
        if alt not in existing_names:
            return alt
    return f"{stem[:120]}_{os.urandom(3).hex()}.mkv"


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
    if scope != "history_only":
        for qid, item in (queue or {}).items():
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
            meta = (queue_meta or {}).get(qid)
            if isinstance(meta, dict):
                uid = str(meta.get("file_unique_id") or "").strip()
                if uid:
                    keys.add(uid)
                if meta.get("yt_url"):
                    uk = dedup_url_key(str(meta["yt_url"]))
                    if uk:
                        keys.add(uk)
                if meta.get("yt_extractor") and meta.get("yt_id"):
                    keys.add(
                        canonical_item_id(
                            {"extractor": meta["yt_extractor"], "id": meta["yt_id"]}
                        )
                    )
    if scope != "queue_only":
        if isinstance(history_seen, dict):
            for uid in history_seen:
                text = str(uid or "").strip()
                if text:
                    keys.add(text)
        for rec in history_records or ():
            if not isinstance(rec, dict):
                continue
            uid = str(rec.get("file_unique_id") or "").strip()
            if uid:
                keys.add(uid)
            for field in ("yt_url", "source_url"):
                raw = rec.get(field)
                if isinstance(raw, str) and raw.strip():
                    uk = dedup_url_key(raw)
                    if uk:
                        keys.add(uk)
            if rec.get("yt_extractor") and rec.get("yt_id"):
                keys.add(
                    canonical_item_id(
                        {"extractor": rec["yt_extractor"], "id": rec["yt_id"]}
                    )
                )
    return keys


def partition_duplicates(
    items: list[dict[str, Any]],
    queue: dict[Any, Any] | None = None,
    queue_meta: dict[Any, Any] | None = None,
    history_seen: dict[str, Any] | None = None,
    history_records: Any = (),
    *,
    scope: str = "both",
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Split extracted items into (new_items, duplicate_items), also deduplicating within the batch."""
    seen = collect_existing_dedup_keys(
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


def effective_concurrent_fragments(requested: Any = None) -> int:
    """Bound concurrent fragment downloads to [1, 12] scaled to container RAM headroom."""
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
    try:
        from bot.utils.telemetry import read_container_memory

        mem = read_container_memory()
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


def effective_range_connections(requested: Any = None) -> int:
    """Bound parallel HTTP byte-range connections to [1, 6] scaled to container RAM headroom."""
    raw = os.environ.get("YTDLP_RANGE_CONNECTIONS") if requested is None else requested
    try:
        target = int(raw) if raw not in (None, "") else 4
    except (TypeError, ValueError):
        target = 4
    target = max(1, min(6, target))
    return min(target, effective_concurrent_fragments(target))


def effective_range_threshold_bytes() -> int:
    """Minimum file size before enabling parallel HTTP byte-range downloads (default 8 MiB)."""
    raw = os.environ.get("YTDLP_RANGE_THRESHOLD_BYTES")
    try:
        val = int(raw) if raw not in (None, "") else 8 * 1024 * 1024
    except (TypeError, ValueError):
        val = 8 * 1024 * 1024
    return max(1 << 20, min(256 << 20, val))


def _resolve_cookies_and_headers() -> tuple[str | None, dict[str, str]]:
    cookies_file: str | None = None
    raw_cookies = (
        os.environ.get("YTDLP_COOKIES_FILE")
        or getattr(conf, "YTDLP_COOKIES_FILE", "")
        or ""
    ).strip()
    if raw_cookies:
        p = Path(raw_cookies)
        try:
            if p.is_file() and os.access(p, os.R_OK):
                cookies_file = str(p.absolute())
        except OSError:
            cookies_file = None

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
                    if ks and "\r" not in ks and "\n" not in ks and "\r" not in vs and "\n" not in vs:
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


_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_WORKER_SCRUB_PATTERNS = (
    (
        re.compile(
            r"""(?i)(["'](?:(?:set-)?cookie|(?:proxy-)?authorization|x-(?:api-key|auth|access|session)(?:-[a-z0-9]+)*)["']\s*:\s*["'])([^"']*)(["'])"""
        ),
        r"\1[REDACTED]\3",
    ),
    (
        re.compile(
            r"(?i)\b((?:(?:set-)?cookie|(?:proxy-)?authorization|x-(?:api-key|auth|access|session)(?:-[a-z0-9]+)*)\s*:\s*)([^\r\n]+)"
        ),
        r"\1[REDACTED]",
    ),
    (
        re.compile(
            r"(?i)(?<![a-z0-9_])((?:account[_-]?token|api[_-]?key|access[_-]?token|auth(?:[_-]?token)?|token|secret|password|passwd|session(?:id)?|cookie|sig(?:nature)?|ex|x-amz-signature|x-amz-security-token)\s*[=:]\s*)([^&\s;\"',]+)"
        ),
        r"\1[REDACTED]",
    ),
)


def _scrub_worker_text(text: Any, *, max_len: int = 800, from_tail: bool = False) -> str:
    """Scrub cookies, auth headers, tokens, and ANSI escapes before collapsing to a single line."""
    raw = _ANSI_ESCAPE_RE.sub("", str(text or ""))
    if not raw:
        return ""
    for pat, repl in _WORKER_SCRUB_PATTERNS:
        raw = pat.sub(repl, raw)
    raw = scrub_log_secrets(raw)
    cleaned = " ".join(raw.split())
    if len(cleaned) > max_len:
        if from_tail:
            return "…" + cleaned[-(max_len - 1) :]
        return cleaned[: max_len - 1] + "…"
    return cleaned


async def _read_stderr_tail(stderr_task: asyncio.Task[bytes] | None) -> str:
    if stderr_task is None or stderr_task.cancelled():
        return ""
    try:
        raw = (
            stderr_task.result()
            if stderr_task.done()
            else await asyncio.wait_for(stderr_task, timeout=1.0)
        )
    except (TimeoutError, asyncio.CancelledError, OSError):
        return ""
    return raw.decode("utf-8", errors="replace") if isinstance(raw, (bytes, bytearray)) else str(raw or "")


def _log_worker_failure(
    operation: str,
    rc: int,
    error_box: dict[str, Any],
    stderr_text: str,
) -> None:
    err_code = _scrub_worker_text(error_box.get("code") or "", max_len=40) or "unknown"
    safe_msg = _scrub_worker_text(error_box.get("message") or "", max_len=240)
    safe_detail = _scrub_worker_text(error_box.get("detail") or "", max_len=300)
    safe_stderr = _scrub_worker_text(stderr_text, max_len=800, from_tail=True)
    LOGS.error(
        "[ytdlp] %s worker failed rc=%s code=%s message=%r detail=%r stderr=%r",
        operation,
        rc,
        err_code,
        safe_msg,
        safe_detail,
        safe_stderr,
    )


async def _authorize(
    proc,
    *,
    on_progress: Callable[[dict[str, Any]], Any] | None = None,
    on_result: Callable[[dict[str, Any]], Any] | None = None,
    on_error: Callable[[dict[str, Any]], Any] | None = None,
) -> int:
    """Authorize worker URL/TCP requests and dispatch structured progress/result messages."""
    while line := await _readline_bounded(proc.stdout):
        msg = json.loads(line)
        if isinstance(msg, str):
            await resolve_and_validate_public_http_url(msg, fail_closed_on_dns_error=True)
            proc.stdin.write(b"ok\n")
            await proc.stdin.drain()
            continue
        if not isinstance(msg, dict):
            raise ValueError("Invalid message from yt-dlp worker")  # noqa: TRY004
        mtype = msg.get("type")
        if mtype == "auth":
            await resolve_and_validate_public_http_url(
                msg.get("url"), fail_closed_on_dns_error=True
            )
            proc.stdin.write(b"ok\n")
            await proc.stdin.drain()
        elif mtype == "progress":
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


async def _spawn_worker(folder: str, payload: dict[str, Any]):
    worker_payload = dict(payload)
    if "extra_sys_path" not in worker_payload:
        worker_payload["extra_sys_path"] = _collect_worker_site_paths(folder)
    popen_kw = {"start_new_session": True} if os.name != "nt" else {}
    proc = await asyncio.create_subprocess_exec(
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
    proc.stdin.write((json.dumps(worker_payload) + "\n").encode())
    await proc.stdin.drain()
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
    folder: str,
    stderr_task: asyncio.Task[bytes] | None = None,
) -> None:
    if proc is not None:
        if proc.returncode is None:
            _terminate_proc_group(proc)
        await proc.wait()
        try:
            proc.stdin.close()
        except (OSError, AttributeError):
            pass
    if reader is not None:
        reader.cancel()
        await asyncio.gather(reader, return_exceptions=True)
    if stderr_task is not None:
        if not stderr_task.done():
            stderr_task.cancel()
        await asyncio.gather(stderr_task, return_exceptions=True)
    await asyncio.to_thread(shutil.rmtree, folder, ignore_errors=True)


async def _shielded_cleanup_worker(
    proc,
    reader,
    folder: str,
    stderr_task: asyncio.Task[bytes] | None = None,
) -> None:
    """Shield cleanup against task cancellation so child process groups are always reaped."""
    cleanup_task = asyncio.create_task(_cleanup_worker(proc, reader, folder, stderr_task))
    try:
        await asyncio.shield(cleanup_task)
    except asyncio.CancelledError:
        await asyncio.gather(cleanup_task, return_exceptions=True)
        raise


async def extract_collection(
    url: str,
    *,
    max_items: int | str | None = None,
    start: int | None = None,
    end: int | None = None,
    order: str = "as-listed",
    cancelled: Callable[[], bool] = lambda: False,
    timeout: float | None = None,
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
    if max_items is None:
        max_items = int(
            getattr(_bot, "ytdlp_max_playlist_items", DEFAULT_MAX_PLAYLIST_ITEMS)
            or DEFAULT_MAX_PLAYLIST_ITEMS
        )
    elif isinstance(max_items, str) and max_items.strip().lower() == "all":
        max_items = MAX_PLAYLIST_ITEMS_LIMIT
    if isinstance(max_items, bool) or not 1 <= int(max_items) <= MAX_PLAYLIST_ITEMS_LIMIT:
        raise ValueError(f"Item limit must be between 1 and {MAX_PLAYLIST_ITEMS_LIMIT}")
    max_items = int(max_items)

    if timeout is None:
        timeout = 360.0 if max_items > 1000 else 240.0 if max_items > 200 else 120.0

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

    reserve = max(0, int(float(conf.DISK_MIN_FREE_GB or 0) * (1 << 30)))
    folder = await asyncio.to_thread(tempfile.mkdtemp, prefix=".yt-ext-")
    cookies_file, headers = _resolve_cookies_and_headers()
    result_box: dict[str, Any] = {}
    error_box: dict[str, Any] = {}
    proc = reader = stderr_task = None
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
        proc = await _spawn_worker(folder, payload)
        stderr_task = asyncio.create_task(_drain_stderr(getattr(proc, "stderr", None)))
        reader = asyncio.create_task(
            _authorize(
                proc,
                on_result=lambda m: result_box.update(m),
                on_error=lambda m: error_box.update(m),
            )
        )
        async with asyncio.timeout(timeout):
            while not reader.done():
                if cancelled():
                    raise asyncio.CancelledError
                await asyncio.wait({reader}, timeout=0.25)
            rc = await reader
        if rc:
            err_code = error_box.get("code")
            if err_code == "unsupported" and _fallback_extractor is not None and has_gallery_dl():
                stderr_tail = await _read_stderr_tail(stderr_task)
                _log_worker_failure("extract", rc, error_box, stderr_tail)
                return await _fallback_extractor(
                    clean_url,
                    max_items=max_items,
                    start=start,
                    end=end,
                    order=norm_order,
                    cancelled=cancelled,
                )
            stderr_tail = await _read_stderr_tail(stderr_task)
            _log_worker_failure("extract", rc, error_box, stderr_tail)
            msg = str(error_box.get("message") or "yt-dlp could not extract metadata for this URL.")
            raise RuntimeError(msg)
        items = _sanitize_extracted_items(list(result_box.get("items") or ()))
        if not items:
            raise RuntimeError("No playable public video URLs found at this link.")
        kind = str(result_box.get("kind") or ("playlist" if len(items) > 1 else "single"))
        if kind not in ("single", "playlist", "profile"):
            kind = "playlist" if len(items) > 1 else "single"
        return {
            "kind": kind,
            "title": str(result_box.get("title") or "").strip()[:200],
            "uploader": str(result_box.get("uploader") or "").strip()[:120],
            "extractor": str(result_box.get("extractor") or "").strip()[:80],
            "url": normalize_media_url(clean_url),
            "total_discovered": int(result_box.get("total_discovered") or len(items)),
            "truncated": bool(result_box.get("truncated", False)),
            "items": items,
        }
    finally:
        await _shielded_cleanup_worker(proc, reader, folder, stderr_task)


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
    audio_out_idx = 0
    bsf_args: list[str] = []
    if has_explicit_video or has_explicit_audio:
        for idx, (_, meta) in enumerate(stream_entries):
            vcodec = str(meta.get("vcodec") or "").lower()
            acodec = str(meta.get("acodec") or "").lower()
            proto = str(meta.get("protocol") or "").lower()
            if vcodec not in ("", "none"):
                argv.extend(["-map", f"{idx}:v:0"])
            if acodec not in ("", "none"):
                argv.extend(["-map", f"{idx}:a:0"])
                if proto.startswith("m3u8") and acodec.startswith(("aac", "mp4a")):
                    bsf_args.extend([f"-bsf:a:{audio_out_idx}", "aac_adtstoasc"])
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
    proc = await asyncio.create_subprocess_exec(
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
        async def _reap_merge_proc() -> None:
            if proc.returncode is None:
                _terminate_proc_group(proc)
            await proc.wait()

        reap_task = asyncio.create_task(_reap_merge_proc())
        try:
            await asyncio.shield(reap_task)
        except asyncio.CancelledError:
            await asyncio.gather(reap_task, return_exceptions=True)
            raise
        raise
    finally:
        if not stderr_task.done():
            stderr_task.cancel()
        await asyncio.gather(stderr_task, return_exceptions=True)


async def download(
    url: str,
    target: str | Path,
    height: Any = None,
    *,
    cancelled: Callable[[], bool] = lambda: False,
    on_progress: Callable[[dict[str, Any]], Any] | None = None,
    concurrent_fragments: int | None = None,
    range_connections: int | None = None,
) -> str:
    """Download a single video via the isolated SSRF-guarded worker and merge streams in parent."""
    url, quality = await validate(url, height)
    target = Path(target).absolute()
    reserve = max(0, int(float(conf.DISK_MIN_FREE_GB or 0) * (1 << 30)))
    await asyncio.to_thread(target.parent.mkdir, parents=True, exist_ok=True)
    await _guard(target.parent, reserve)
    folder = await asyncio.to_thread(tempfile.mkdtemp, dir=target.parent, prefix=".yt-")
    cookies_file, headers = _resolve_cookies_and_headers()
    fragments = effective_concurrent_fragments(concurrent_fragments)
    range_conns = effective_range_connections(range_connections)
    result_box: dict[str, Any] = {}
    error_box: dict[str, Any] = {}
    proc = reader = stderr_task = None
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
        }
        if cookies_file:
            payload["cookies_file"] = cookies_file
        if headers:
            payload["headers"] = headers
        proc = await _spawn_worker(folder, payload)
        stderr_task = asyncio.create_task(_drain_stderr(getattr(proc, "stderr", None)))
        reader = asyncio.create_task(
            _authorize(
                proc,
                on_progress=on_progress,
                on_result=lambda m: result_box.update(m),
                on_error=lambda m: error_box.update(m),
            )
        )
        async with asyncio.timeout(3600):
            while not reader.done():
                if cancelled():
                    raise asyncio.CancelledError
                await _guard(folder, reserve)
                await asyncio.wait({reader}, timeout=0.25)
            rc = await reader
            if rc:
                stderr_tail = await _read_stderr_tail(stderr_task)
                _log_worker_failure("download", rc, error_box, stderr_tail)
                err_msg = error_box.get("message")
                raise RuntimeError(
                    str(err_msg)
                    if err_msg
                    else "yt-dlp failed. Check the URL, height cap and available space."
                )
        await _guard(folder, reserve)
        folder_path = Path(folder)
        files = list(result_box.get("files") or ())
        if len(files) >= 2:
            source = await _merge_streams(
                files, folder_path, reserve=reserve, cancelled=cancelled
            )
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
        if not (await asyncio.to_thread(source.stat)).st_size:
            raise RuntimeError("Empty video from yt-dlp")
        profile = await inspect_local_media(source)
        actual_height = profile.get("height", 0) or 0
        if quality == "best":
            if actual_height <= 0:
                raise RuntimeError("Cannot verify video stream dimensions")
        elif not 0 < actual_height <= int(quality):
            raise RuntimeError("Cannot verify video within the requested height cap")
        if cancelled():
            raise asyncio.CancelledError
        await asyncio.to_thread(os.replace, source, target)
        return str(target)
    finally:
        await _shielded_cleanup_worker(proc, reader, folder, stderr_task)
