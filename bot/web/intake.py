"""SSRF-safe URL validation, direct URL queue enqueue, and full RSS manager for the web dashboard."""

from __future__ import annotations

import asyncio
import ipaddress
import posixpath
import re
import secrets
import shlex
import socket
import time
from typing import Any
from urllib.parse import urlsplit

from aiohttp import web

from bot import LOGS, queue_lock, rss_dict_lock
from bot.config import _bot, conf
from bot.utils import bot_utils, db_utils, os_utils, preset_utils, rss_utils
from bot.utils.queue_utils import QueueSnapshot, bump_queue_version

from .intake_rss import (
    _extract_command_preset,
    _format_filter_expr,
    _parse_filter_expr,
    _rss_check_running,
    _serialize_rss_feed,
    rss_action,
    rss_snapshot,
)
from .intake_uploads import (
    _valid_subtitle,
    attach_subtitle,
    enqueue_torrent,
    probe_url,
    torrent_backend,
    torrent_magnet,
    upload_aux,
)
from .intake_urls import enqueue_bulk_urls, enqueue_direct_url
from .ops import APIError

_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
_NAT64_NET = ipaddress.ip_network("64:ff9b::/96")
_NAT64_LOCAL_NET = ipaddress.ip_network("64:ff9b:1::/48")
_BLOCKED_HOSTS = frozenset(
    {
        "localhost",
        "localhost.localdomain",
        "ip6-localhost",
        "ip6-loopback",
        "metadata",
        "metadata.google.internal",
        "metadata.goog",
        "instance-data",
        "0.0.0.0",
    }
)
_BLOCKED_SUFFIXES = (
    ".localhost",
    ".local",
    ".internal",
    ".home.arpa",
    ".lan",
)
_ALLOWED_RSS_COMMANDS = frozenset({"/l", "/leech", "/ql", "/qbleech"})

_rss_check_task: asyncio.Task[Any] | None = None


def _is_forbidden_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip_obj, ipaddress.IPv6Address):
        if ip_obj.ipv4_mapped is not None and _is_forbidden_ip(ip_obj.ipv4_mapped):
            return True
        if ip_obj.sixtofour is not None and _is_forbidden_ip(ip_obj.sixtofour):
            return True
        if ip_obj.teredo is not None:
            server_ip, client_ip = ip_obj.teredo
            if _is_forbidden_ip(server_ip) or _is_forbidden_ip(client_ip):
                return True
        if ip_obj in _NAT64_NET or ip_obj in _NAT64_LOCAL_NET:
            return True
    if (
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    ):
        return True
    return isinstance(ip_obj, ipaddress.IPv4Address) and ip_obj in _CGNAT_NET


def validate_public_http_url(raw_url: Any) -> str:
    """Validate an HTTP/HTTPS URL and reject loopback, link-local, RFC1918, and private hosts (SSRF guard)."""
    if not isinstance(raw_url, str):
        raise APIError("URL must be a string", 400)
    url = raw_url.strip()
    if not url or len(url) > 2048:
        raise APIError("A valid HTTP/HTTPS URL is required", 400)
    if any(ch.isspace() or ord(ch) < 32 for ch in url):
        raise APIError("URL must not contain whitespace or control characters", 400)
    if "\\" in url:
        raise APIError("URL must not contain backslashes", 400)

    try:
        parsed = urlsplit(url)
        _ = parsed.port
    except ValueError:
        raise APIError("Malformed URL or invalid port", 400) from None

    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise APIError("Only http:// and https:// URLs are allowed", 400)
    if (
        parsed.username is not None
        or parsed.password is not None
        or "@" in (parsed.netloc or "")
    ):
        raise APIError("URLs with embedded credentials are not allowed", 400)

    raw_host = parsed.hostname
    if not raw_host:
        raise APIError("URL must include a hostname", 400)
    if any(ord(ch) > 127 for ch in raw_host):
        raise APIError("Non-ASCII hostnames are not allowed", 400)
    host = raw_host.strip().lower().rstrip(".")
    if not host:
        raise APIError("URL must include a hostname", 400)

    if host in _BLOCKED_HOSTS or any(host.endswith(sfx) for sfx in _BLOCKED_SUFFIXES):
        raise APIError("Private, local, or metadata hostnames are not allowed", 400)

    # Reject IPv4/IPv6 literals in private/loopback/link-local/CGNAT ranges
    try:
        ip_obj = ipaddress.ip_address(host)
    except ValueError:
        ip_obj = None
    if ip_obj is not None:
        if _is_forbidden_ip(ip_obj):
            raise APIError(
                "Private, loopback, or link-local IP addresses are not allowed", 400
            )
        return url

    # Catch decimal/hex/octal/shorthand IPv4 literals (e.g. 2130706433, 0x7f000001, 127.1, 0177.0.0.1)
    try:
        packed = socket.inet_aton(host)
    except OSError:
        packed = None
    if packed is not None:
        ip4 = ipaddress.IPv4Address(packed)
        if _is_forbidden_ip(ip4):
            raise APIError(
                "Private, loopback, or link-local IP addresses are not allowed", 400
            )
        return url

    # Require a dotted public hostname so bare internal service names (e.g. redis, mongo) are rejected
    if "." not in host:
        raise APIError("URL hostname must be a public domain or public IP", 400)

    return url


class RetryableHostnameLookup(APIError):
    """A fail-closed DNS lookup that can succeed on a future poll."""


async def resolve_and_validate_public_http_url(
    raw_url: Any,
    *,
    fail_closed_on_dns_error: bool = False,
) -> str:
    """Validate URL syntax and resolve A/AAAA records off the blocking path to block SSRF rebinding."""
    url = validate_public_http_url(raw_url)
    parsed = urlsplit(url)
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    try:
        ipaddress.ip_address(host)
        return url
    except ValueError:
        pass
    try:
        socket.inet_aton(host)
        return url
    except OSError:
        pass

    port = parsed.port or (443 if (parsed.scheme or "").lower() == "https" else 80)
    try:
        infos = await asyncio.wait_for(
            asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM),
            timeout=3.0,
        )
    except (OSError, TimeoutError) as exc:
        if fail_closed_on_dns_error:
            terminal = isinstance(exc, socket.gaierror) and exc.errno in (
                socket.EAI_NONAME,
                getattr(socket, "EAI_NODATA", socket.EAI_NONAME),
            )
            error = APIError if terminal else RetryableHostnameLookup
            raise error(f"Hostname resolution failed: {host}", 400) from exc
        return url

    if fail_closed_on_dns_error and not infos:
        raise APIError(f"Hostname resolved to no addresses: {host}", 400)

    for info in infos:
        sockaddr = info[4]
        if not sockaddr:
            continue
        addr_str = str(sockaddr[0]).split("%", 1)[0]
        try:
            ip_obj = ipaddress.ip_address(addr_str)
        except ValueError:
            if fail_closed_on_dns_error:
                raise APIError(
                    "Hostname resolved to an invalid IP address", 400
                ) from None
            continue
        if _is_forbidden_ip(ip_obj):
            raise APIError(
                "Hostname resolves to a private, loopback, or link-local IP address",
                400,
            )
    return url


def _resume_rss_scheduler() -> None:
    rss_chat = str(getattr(conf, "RSS_CHAT", "") or "").strip()
    if not rss_chat or rss_chat == "0":
        return
    # Match the Telegram subscription/resume path: the RSS job can be paused
    # or removed while the shared scheduler remains running. Wake just that
    # job without restarting or resuming unrelated scheduled work.
    rss_utils.resume_rss_job()


def _primary_owner_id() -> int:
    raw = str(getattr(conf, "OWNER", "") or "").split()
    if raw:
        try:
            return int(raw[0])
        except ValueError:
            pass
    return 0


def _sanitize_optional_rename(raw_rename: Any) -> str | None:
    from bot.utils import media_naming

    if raw_rename is None:
        return None
    if not isinstance(raw_rename, str):
        raise APIError("Rename must be a string", 400)
    trimmed = raw_rename.strip()
    if not trimmed:
        return None
    if (
        "/" in trimmed
        or "\\" in trimmed
        or ".." in trimmed
        or "\x00" in trimmed
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in trimmed)
    ):
        raise APIError(
            "Invalid filename: path separators and traversal are not allowed", 400
        )
    clean = media_naming.sanitize_explicit_rename(trimmed, default_ext="")
    if not clean or len(clean.encode("utf-8")) > 200:
        raise APIError("Invalid filename", 400)
    return clean


def _derive_url_filename_with_flag(
    url: str,
    *,
    known_title: str | None = None,
    content_disposition: str | None = None,
    ext: str = ".mkv",
    existing_names: set[str] | None = None,
    prefer_direct_leaf: bool = True,
    suffix_counters: dict[tuple[str, str, int], int] | None = None,
) -> tuple[str, bool]:
    from bot.utils import media_naming

    return media_naming.derive_provisional_filename(
        url,
        known_title=known_title,
        content_disposition=content_disposition,
        ext=ext,
        existing_names=existing_names,
        prefer_direct_leaf=prefer_direct_leaf,
        suffix_counters=suffix_counters,
    )


def _derive_url_filename(
    url: str,
    *,
    known_title: str | None = None,
    content_disposition: str | None = None,
    ext: str = ".mkv",
    existing_names: set[str] | None = None,
    prefer_direct_leaf: bool = True,
) -> str:
    name, _is_prov = _derive_url_filename_with_flag(
        url,
        known_title=known_title,
        content_disposition=content_disposition,
        ext=ext,
        existing_names=existing_names,
        prefer_direct_leaf=prefer_direct_leaf,
    )
    return name


def _insert_normal_job(key, entry, meta):
    from bot.workers.handlers.queue import _insert_queue_item_with_priority

    _insert_queue_item_with_priority(_bot.queue, key, entry, 1, _bot.queue_meta)
    meta.setdefault("enqueued_at", time.time())
    _bot.queue_meta[key] = meta
    bump_queue_version()


def _parse_optional_collection_args(
    data: dict[str, Any],
) -> tuple[int | None, int | None, int | None, str]:
    def _opt_int(key: str) -> int | None:
        raw = data.get(key)
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            return None
        if isinstance(raw, bool):
            raise APIError(f"Invalid {key}", 400)
        if key == "limit" and isinstance(raw, str) and raw.strip().lower() == "all":
            from bot.utils.ytdlp_utils import MAX_PLAYLIST_ITEMS_LIMIT

            return MAX_PLAYLIST_ITEMS_LIMIT
        try:
            return int(raw)
        except (TypeError, ValueError):
            raise APIError(f"Invalid {key}", 400) from None

    max_items = _opt_int("limit")
    start = _opt_int("start")
    end = _opt_int("end")
    order = str(data.get("order") or "as-listed").strip().lower()
    return max_items, start, end, order


def _history_dedup_inputs() -> tuple[dict[str, Any], tuple[dict[str, Any], ...]]:
    from bot.utils.history_utils import history_records_for_dedup

    hist = getattr(_bot, "encode_history", None)
    seen = (
        hist.get("seen_unique_ids")
        if isinstance(hist, dict) and isinstance(hist.get("seen_unique_ids"), dict)
        else {}
    )
    return seen, history_records_for_dedup()


async def detect_url_intake_mode(
    raw_url: str,
    *,
    probe_network: bool = True,
) -> dict[str, Any]:
    """Deterministically classify a URL as magnet, direct HTTP media, collection, or yt-dlp.

    Uses zero-network registry fast-paths first, and falls back to an SSRF-validated HEAD /
    512-byte range GET probe only for unknown URLs without a recognized file extension.
    """
    from bot.utils import media_registry

    url = str(raw_url or "").strip()
    if url.lower().startswith("magnet:"):
        return {"mode": "magnet", "yt": False, "quality": None, "reason": "magnet"}

    if media_registry.looks_like_collection_url(url):
        return {
            "mode": "collection",
            "yt": True,
            "quality": "best",
            "reason": "collection_pattern",
        }
    if media_registry.is_known_extractor_url(url):
        return {"mode": "ytdlp", "yt": True, "quality": "best", "reason": "known_host"}
    if media_registry.is_manifest_url(url):
        return {
            "mode": "ytdlp",
            "yt": True,
            "quality": "best",
            "reason": "manifest_ext",
        }
    if media_registry.is_direct_video_url(url):
        return {"mode": "direct", "yt": False, "quality": None, "reason": "direct_ext"}

    if not probe_network or not url.lower().startswith(("http://", "https://")):
        return {
            "mode": "direct",
            "yt": False,
            "quality": None,
            "reason": "default_direct",
        }

    try:
        import aiohttp

        from bot.utils.public_http import request as public_request

        url = await resolve_and_validate_public_http_url(
            url, fail_closed_on_dns_error=True
        )
        ctype = ""
        content_disposition = ""
        head_bytes = b""
        need_range_get = True
        try:
            async with public_request("HEAD", url, timeout=5) as resp:
                if resp.status < 400:
                    ctype = (
                        str(resp.headers.get("Content-Type") or "")
                        .lower()
                        .split(";", 1)[0]
                        .strip()
                    )
                    content_disposition = str(
                        resp.headers.get("Content-Disposition") or ""
                    ).strip()
                    if ctype and ctype not in ("application/octet-stream", "text/plain"):
                        need_range_get = False
        except (TimeoutError, aiohttp.ClientError, ValueError, OSError):
            need_range_get = True

        if need_range_get:
            try:
                async with public_request(
                    "GET",
                    url,
                    headers={"Range": "bytes=0-511", "Accept-Encoding": "identity"},
                    timeout=5,
                ) as resp:
                    if resp.status in (200, 206):
                        if not ctype:
                            ctype = (
                                str(resp.headers.get("Content-Type") or "")
                                .lower()
                                .split(";", 1)[0]
                                .strip()
                            )
                        if not content_disposition:
                            content_disposition = str(
                                resp.headers.get("Content-Disposition") or ""
                            ).strip()
                        async for chunk in resp.content.iter_chunked(512):
                            head_bytes += chunk[: 512 - len(head_bytes)]
                            if len(head_bytes) >= 512:
                                break
            except (TimeoutError, aiohttp.ClientError, ValueError, OSError):
                pass

        extra_cd = (
            {"content_disposition": content_disposition} if content_disposition else {}
        )
        if ctype in (
            "text/html",
            "application/xhtml+xml",
            "application/vnd.apple.mpegurl",
            "application/x-mpegurl",
            "application/dash+xml",
        ):
            return {
                "mode": "ytdlp",
                "yt": True,
                "quality": "best",
                "reason": "html_or_manifest",
                **extra_cd,
            }
        if ctype.startswith("video/"):
            return {
                "mode": "direct",
                "yt": False,
                "quality": None,
                "reason": "video_content_type",
                **extra_cd,
            }
        if head_bytes:
            if head_bytes.lstrip(b"\xef\xbb\xbf \t\r\n").startswith(b"#EXTM3U"):
                return {
                    "mode": "ytdlp",
                    "yt": True,
                    "quality": "best",
                    "reason": "hls_magic",
                    **extra_cd,
                }
            if media_registry.looks_like_html_or_error_page(head_bytes):
                return {
                    "mode": "ytdlp",
                    "yt": True,
                    "quality": "best",
                    "reason": "html_magic",
                    **extra_cd,
                }
            if media_registry.looks_like_media_magic(head_bytes):
                return {
                    "mode": "direct",
                    "yt": False,
                    "quality": None,
                    "reason": "video_magic",
                    **extra_cd,
                }
    except APIError:
        raise
    except Exception as exc:  # noqa: BLE001
        LOGS.debug(
            "[intake] auto-detect probe fallback for %s: %s", url.split("?", 1)[0], exc
        )

    return {"mode": "direct", "yt": False, "quality": None, "reason": "probe_fallback"}


def _intake_flags(data):
    for key in ("force", "allow_duplicate", "expand_collections"):
        if key in data and type(data[key]) is not bool:
            raise APIError(f"{key} must be a boolean", 400)
    return data.get("force", False) or data.get("allow_duplicate", False), data.get(
        "expand_collections", False
    )


MAX_BULK_URLS = 100
MAX_BULK_COLLECTIONS = 20
MAX_BULK_EXPANDED_ITEMS = 250


AUX_LIMIT = 5 * 1024 * 1024

__all__ = [
    "LOGS",
    "APIError",
    "Any",
    "QueueSnapshot",
    "RetryableHostnameLookup",
    "_bot",
    "_derive_url_filename",
    "_derive_url_filename_with_flag",
    "_extract_command_preset",
    "_format_filter_expr",
    "_history_dedup_inputs",
    "_insert_normal_job",
    "_intake_flags",
    "_is_forbidden_ip",
    "_parse_filter_expr",
    "_parse_optional_collection_args",
    "_primary_owner_id",
    "_resume_rss_scheduler",
    "_rss_check_running",
    "_sanitize_optional_rename",
    "_serialize_rss_feed",
    "_valid_subtitle",
    "asyncio",
    "attach_subtitle",
    "bot_utils",
    "bump_queue_version",
    "conf",
    "db_utils",
    "detect_url_intake_mode",
    "enqueue_bulk_urls",
    "enqueue_direct_url",
    "enqueue_torrent",
    "ipaddress",
    "os_utils",
    "posixpath",
    "preset_utils",
    "probe_url",
    "queue_lock",
    "re",
    "resolve_and_validate_public_http_url",
    "rss_action",
    "rss_dict_lock",
    "rss_snapshot",
    "rss_utils",
    "secrets",
    "shlex",
    "socket",
    "time",
    "torrent_backend",
    "torrent_magnet",
    "upload_aux",
    "urlsplit",
    "validate_public_http_url",
    "web",
]
