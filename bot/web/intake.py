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
    if parsed.username is not None or parsed.password is not None or "@" in (parsed.netloc or ""):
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
            raise APIError("Private, loopback, or link-local IP addresses are not allowed", 400)
        return url

    # Catch decimal/hex/octal/shorthand IPv4 literals (e.g. 2130706433, 0x7f000001, 127.1, 0177.0.0.1)
    try:
        packed = socket.inet_aton(host)
    except OSError:
        packed = None
    if packed is not None:
        ip4 = ipaddress.IPv4Address(packed)
        if _is_forbidden_ip(ip4):
            raise APIError("Private, loopback, or link-local IP addresses are not allowed", 400)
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
            asyncio.get_running_loop().getaddrinfo(
                host, port, type=socket.SOCK_STREAM
            ),
            timeout=3.0,
        )
    except (OSError, TimeoutError) as exc:
        if fail_closed_on_dns_error:
            terminal = isinstance(exc, socket.gaierror) and exc.errno in (
                socket.EAI_NONAME, getattr(socket, "EAI_NODATA", socket.EAI_NONAME)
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
                raise APIError("Hostname resolved to an invalid IP address", 400) from None
            continue
        if _is_forbidden_ip(ip_obj):
            raise APIError("Hostname resolves to a private, loopback, or link-local IP address", 400)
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
        raise APIError("Invalid filename: path separators and traversal are not allowed", 400)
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
) -> tuple[str, bool]:
    from bot.utils import media_naming

    return media_naming.derive_provisional_filename(
        url,
        known_title=known_title,
        content_disposition=content_disposition,
        ext=ext,
        existing_names=existing_names,
        prefer_direct_leaf=prefer_direct_leaf,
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
    import time
    meta.setdefault("enqueued_at", time.time())
    _bot.queue_meta[key] = meta
    bump_queue_version()


def _parse_optional_collection_args(data: dict[str, Any]) -> tuple[int | None, int | None, int | None, str]:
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
    seen = hist.get("seen_unique_ids") if isinstance(hist, dict) and isinstance(hist.get("seen_unique_ids"), dict) else {}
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
        return {"mode": "collection", "yt": True, "quality": "best", "reason": "collection_pattern"}
    if media_registry.is_known_extractor_url(url):
        return {"mode": "ytdlp", "yt": True, "quality": "best", "reason": "known_host"}
    if media_registry.is_manifest_url(url):
        return {"mode": "ytdlp", "yt": True, "quality": "best", "reason": "manifest_ext"}
    if media_registry.is_direct_video_url(url):
        return {"mode": "direct", "yt": False, "quality": None, "reason": "direct_ext"}

    if not probe_network or not url.lower().startswith(("http://", "https://")):
        return {"mode": "direct", "yt": False, "quality": None, "reason": "default_direct"}

    try:
        import aiohttp

        from bot.utils.public_http import request as public_request

        url = await resolve_and_validate_public_http_url(url, fail_closed_on_dns_error=True)
        ctype = ""
        content_disposition = ""
        head_bytes = b""
        need_range_get = True
        try:
            async with public_request("HEAD", url, timeout=5) as resp:
                if resp.status < 400:
                    ctype = str(resp.headers.get("Content-Type") or "").lower().split(";", 1)[0].strip()
                    content_disposition = str(resp.headers.get("Content-Disposition") or "").strip()
                    if ctype and ctype != "application/octet-stream":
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
                            ctype = str(resp.headers.get("Content-Type") or "").lower().split(";", 1)[0].strip()
                        if not content_disposition:
                            content_disposition = str(resp.headers.get("Content-Disposition") or "").strip()
                        async for chunk in resp.content.iter_chunked(512):
                            head_bytes += chunk[: 512 - len(head_bytes)]
                            if len(head_bytes) >= 512:
                                break
            except (TimeoutError, aiohttp.ClientError, ValueError, OSError):
                pass

        extra_cd = {"content_disposition": content_disposition} if content_disposition else {}
        if ctype in (
            "text/html",
            "application/xhtml+xml",
            "application/vnd.apple.mpegurl",
            "application/x-mpegurl",
            "application/dash+xml",
        ):
            return {"mode": "ytdlp", "yt": True, "quality": "best", "reason": "html_or_manifest", **extra_cd}
        if ctype.startswith("video/"):
            return {"mode": "direct", "yt": False, "quality": None, "reason": "video_content_type", **extra_cd}
        if head_bytes:
            if media_registry.looks_like_html_or_error_page(head_bytes):
                return {"mode": "ytdlp", "yt": True, "quality": "best", "reason": "html_magic", **extra_cd}
            if media_registry.looks_like_media_magic(head_bytes):
                return {"mode": "direct", "yt": False, "quality": None, "reason": "video_magic", **extra_cd}
    except APIError:
        raise
    except Exception as exc:  # noqa: BLE001
        LOGS.debug("[intake] auto-detect probe fallback for %s: %s", url.split("?", 1)[0], exc)

    return {"mode": "direct", "yt": False, "quality": None, "reason": "probe_fallback"}


def _intake_flags(data):
    for key in ("force", "allow_duplicate", "expand_collections"):
        if key in data and type(data[key]) is not bool:
            raise APIError(f"{key} must be a boolean", 400)
    return data.get("force", False) or data.get("allow_duplicate", False), data.get("expand_collections", False)


async def enqueue_direct_url(
    data: dict[str, Any],
    *,
    identity_fn,
    save_fn,
) -> dict[str, Any]:
    """Validate and enqueue a direct HTTP(S) media URL or lazy yt-dlp collection into `_bot.queue`."""
    from bot.utils import media_registry
    from bot.utils.ytdlp_utils import configured_url_dedup_scope

    allow_duplicate, expand_collections = _intake_flags(data)
    scope = configured_url_dedup_scope()
    clean_url = await resolve_and_validate_public_http_url(data.get("url"), fail_closed_on_dns_error=True)

    explicit_yt = "yt" in data
    if explicit_yt and type(data.get("yt")) is not bool:
        raise APIError("Invalid extractor option")
    yt_quality: str | int | None = None
    detected_cd: str | None = None
    if explicit_yt:
        yt_enabled = bool(data.get("yt"))
        detected_mode = "ytdlp" if yt_enabled else "direct"
    else:
        detected = await detect_url_intake_mode(clean_url)
        yt_enabled = bool(detected["yt"])
        detected_mode = str(detected["mode"])
        detected_cd = detected.get("content_disposition") or None
    if yt_enabled:
        from bot.utils.ytdlp_utils import validate

        raw_quality = data.get("quality")
        if raw_quality is None and not explicit_yt:
            raw_quality = "best"
        try:
            clean_url, yt_quality = await validate(clean_url, raw_quality)
        except ValueError as exc:
            raise APIError(str(exc)) from exc
    raw_preset = data.get("preset")
    if raw_preset is not None and not isinstance(raw_preset, str):
        raise APIError("Preset must be a string", 400)
    resolved_preset = ""
    wanted_preset = (raw_preset or "").strip()
    if wanted_preset:
        available = await asyncio.to_thread(preset_utils.load_presets)
        low = wanted_preset.lower()
        if low not in available:
            raise APIError(f"Unknown preset {wanted_preset!r}", 400)
        resolved_preset = low

    ladder_heights = None
    if data.get("ladder"):
        from bot.workers.auto.transcode_ladder import parse_ladder_heights
        spec = data["ladder"]
        if isinstance(spec, list):
            spec = ",".join(map(str, spec))
        if not isinstance(spec, str):
            raise APIError("Invalid ladder")
        ladder_heights = list(parse_ladder_heights(spec))
    target_bytes = target_label = None
    if data.get("target_size"):
        from bot.utils.target_size import parse_target_size_spec
        target_bytes, target_label = parse_target_size_spec(str(data["target_size"]))

    explicit_fields = [key for key in ("preset", "target") if data.get(key if key == "preset" else "target_size")]
    owner_id = _primary_owner_id()

    if yt_enabled:
        from bot.utils.ytdlp_utils import (
            extract_collection,
            looks_like_collection_url,
            partition_duplicates,
        )
        max_items, start, end, order = _parse_optional_collection_args(data)
        want_collection = bool(
            expand_collections
            or data.get("collection")
            or max_items is not None
            or start is not None
            or end is not None
            or looks_like_collection_url(clean_url)
        )
        if want_collection:
            try:
                extracted = await extract_collection(
                    clean_url,
                    max_items=max_items,
                    start=start,
                    end=end,
                    order=order,
                )
            except (ValueError, RuntimeError) as exc:
                classified = media_registry.classify_media_error(str(exc))
                raise APIError(classified["summary"], 400) from exc
            force_name = _sanitize_optional_rename(data.get("rename")) if len(extracted["items"]) == 1 else None
            seen_ids, hist_records = _history_dedup_inputs()
            v_val = bot_utils.get_v()
            f_val = await asyncio.to_thread(bot_utils.get_f)
            added_ids: list[str] = []
            added_names: list[str] = []
            async with queue_lock:
                fresh, skipped = (extracted["items"], []) if allow_duplicate else partition_duplicates(
                    extracted["items"], _bot.queue, _bot.queue_meta, seen_ids, hist_records, scope=scope,
                )
                if not fresh:
                    return {
                        "ok": True,
                        "collection": True,
                        "detected_mode": extracted["kind"],
                        "extractor": extracted.get("extractor") or "",
                        "kind": extracted["kind"],
                        "title": extracted["title"],
                        "enqueued": 0,
                        "duplicates_skipped": len(skipped),
                        "total_discovered": extracted["total_discovered"],
                        "selected": extracted.get("selected", len(extracted["items"])),
                        "truncated": extracted["truncated"],
                        "revision": _bot.queue_version,
                        "ids": [],
                        "name": None,
                        "preset": resolved_preset or None,
                    }
                existing_names = {
                    str(item[0]) for item in _bot.queue.values() if isinstance(item, (list, tuple)) and item
                }
                before = QueueSnapshot()
                stamp = int(time.time() * 1000)
                staged_normal: list[tuple[Any, list[Any]]] = []
                for idx, item in enumerate(fresh):
                    if force_name and len(fresh) == 1:
                        item_name = force_name
                        item_provisional = False
                    else:
                        item_name, item_provisional = _derive_url_filename_with_flag(
                            item["url"],
                            known_title=item.get("title"),
                            ext=".mkv",
                            existing_names=existing_names,
                            prefer_direct_leaf=False,
                        )
                    existing_names.add(item_name)
                    qid = (owner_id, f"web_{stamp}_{idx}_{secrets.token_hex(4)}")
                    while qid in _bot.queue or qid in _bot.queue_meta:
                        qid = (owner_id, f"web_{stamp}_{idx}_{secrets.token_hex(5)}")
                    entry = [
                        item_name,
                        (owner_id, None),
                        (
                            v_val,
                            f_val,
                            ("yt-dlp", "None"),
                            force_name if (force_name and len(fresh) == 1) else None,
                            (True, item["url"]),
                        ),
                    ]
                    meta: dict[str, Any] = {
                        "source": "web",
                        "priority": 1,
                        "source_chat_id": owner_id,
                        "yt_height": yt_quality,
                        "yt_url": item["canonical_url"],
                        "file_unique_id": item["canonical_id"],
                        "explicit_fields": list(explicit_fields),
                    }
                    if allow_duplicate:
                        meta["force_dup"] = True
                    if item_provisional:
                        meta["name_provisional"] = True
                    if item.get("id"):
                        meta["yt_id"] = item["id"]
                    if item.get("extractor"):
                        meta["yt_extractor"] = item["extractor"]
                    if item.get("title"):
                        meta["yt_title"] = item["title"]
                    if item.get("uploader"):
                        meta["yt_uploader"] = item["uploader"]
                    if item.get("duration"):
                        meta["media_seconds"] = float(item["duration"])
                    if extracted.get("title") and extracted["kind"] != "single":
                        meta["yt_collection"] = extracted["title"]
                    if resolved_preset:
                        meta["preset"] = resolved_preset
                    if ladder_heights:
                        meta["ladder"] = list(ladder_heights)
                    if target_bytes is not None:
                        meta["target_size_bytes"] = target_bytes
                        meta["target_size_label"] = target_label
                    _bot.queue_meta[qid] = meta
                    staged_normal.append((qid, entry))
                    added_ids.append(identity_fn(qid))
                    added_names.append(item_name)
                from bot.workers.handlers import queue as queue_facade
                from bot.workers.handlers.queue_enqueue import _batch_insert_queue_items

                _batch_insert_queue_items(_bot.queue, {1: staged_normal}, _bot.queue_meta, queue_facade)
                bump_queue_version()
                if not await before.persist(save_fn):
                    raise web.HTTPServiceUnavailable()
                rev = _bot.queue_version
            return {
                "ok": True,
                "collection": extracted["kind"] != "single" or len(added_ids) > 1,
                "detected_mode": extracted["kind"],
                "extractor": extracted.get("extractor") or "",
                "kind": extracted["kind"],
                "title": extracted["title"],
                "enqueued": len(added_ids),
                "duplicates_skipped": len(skipped),
                "total_discovered": extracted["total_discovered"],
                "selected": extracted.get("selected", len(extracted["items"])),
                "truncated": extracted["truncated"],
                "ids": added_ids,
                "id": added_ids[0],
                "revision": rev,
                "name": added_names[0] if len(added_names) == 1 else f"{len(added_names)} videos",
                "preset": resolved_preset or None,
            }

    force_name = _sanitize_optional_rename(data.get("rename"))
    if force_name:
        name = force_name
        name_is_provisional = False
    else:
        name, name_is_provisional = _derive_url_filename_with_flag(
            clean_url,
            content_disposition=detected_cd,
            ext=".mkv",
            prefer_direct_leaf=(yt_quality is None),
        )
    qid = (owner_id, f"web_{int(time.time() * 1000)}_{secrets.token_hex(3)}")

    entry = [
        name,
        (owner_id, None),
        (
            bot_utils.get_v(),
            await asyncio.to_thread(bot_utils.get_f),
            ("yt-dlp" if yt_quality is not None else "aria2", "None"),
            force_name,
            (True, clean_url),
        ),
    ]

    from bot.utils.ytdlp_utils import (
        collect_existing_dedup_keys,
        dedup_url_key,
        entry_dedup_keys,
        normalize_media_url,
    )

    is_http_url = str(clean_url).lower().startswith(("http://", "https://"))
    url_uid = dedup_url_key(clean_url) if is_http_url else ""

    meta = {
        "source": "web",
        "priority": 1,
        "source_chat_id": owner_id,
    }
    if url_uid:
        meta["file_unique_id"] = url_uid
    if allow_duplicate:
        meta["force_dup"] = True
    if name_is_provisional and not force_name:
        meta["name_provisional"] = True
    if yt_quality is not None:
        meta["yt_height"] = yt_quality
        meta["yt_url"] = normalize_media_url(clean_url)
    if resolved_preset:
        meta["preset"] = resolved_preset
    if ladder_heights:
        meta["ladder"] = list(ladder_heights)
    if target_bytes is not None:
        meta["target_size_bytes"], meta["target_size_label"] = target_bytes, target_label
    meta["explicit_fields"] = explicit_fields

    seen_ids: dict[str, Any] = {}
    hist_records: tuple[dict[str, Any], ...] = ()
    if not allow_duplicate and url_uid:
        seen_ids, hist_records = _history_dedup_inputs()

    async with queue_lock:
        if not allow_duplicate and url_uid:
            existing_keys = collect_existing_dedup_keys(
                queue=_bot.queue,
                queue_meta=_bot.queue_meta,
                history_seen=seen_ids,
                history_records=hist_records,
                scope=scope,
            )
            cand_keys = entry_dedup_keys(
                {"url": clean_url, "webpage_url": clean_url, "file_unique_id": url_uid}
            )
            if cand_keys & existing_keys:
                return {
                    "ok": True,
                    "duplicate": True,
                    "enqueued": 0,
                    "duplicates_skipped": 1,
                    "detected_mode": detected_mode,
                    "revision": _bot.queue_version,
                    "name": None,
                    "message": "Duplicate URL skipped (already in queue or history).",
                }
        if force_name is None:
            existing_names = {
                item[0] for item in _bot.queue.values() if isinstance(item, (list, tuple)) and item
            }
            if name in existing_names:
                from bot.utils import media_naming

                stem, ext = posixpath.splitext(name)
                name = media_naming.disambiguate_filename(stem, ext or ".mkv", existing_names)
                entry[0] = name
        before = QueueSnapshot()
        _insert_normal_job(qid, entry, meta)
        if not await before.persist(save_fn):
            raise web.HTTPServiceUnavailable()

        rev = _bot.queue_version

    return {
        "ok": True,
        "detected_mode": detected_mode,
        "id": identity_fn(qid),
        "revision": rev,
        "name": name,
        "preset": resolved_preset or None,
    }


MAX_BULK_URLS = 100
MAX_BULK_COLLECTIONS = 20
MAX_BULK_EXPANDED_ITEMS = 250


async def enqueue_bulk_urls(
    data: dict[str, Any],
    *,
    identity_fn,
    save_fn,
) -> dict[str, Any]:
    """Queue independently classified single URLs atomically; optionally expand collections."""
    import math

    from bot.utils import media_registry
    from bot.utils.ytdlp_utils import (
        MAX_PLAYLIST_ITEMS_LIMIT,
        canonical_item_id,
        collect_existing_dedup_keys,
        configured_url_dedup_scope,
        dedup_url_key,
        entry_dedup_keys,
        extract_collection,
        normalize_media_url,
    )

    allow_duplicate, expand_collections = _intake_flags(data)
    scope = configured_url_dedup_scope()
    raw_urls = data.get("urls")
    if isinstance(raw_urls, str):
        raw_lines = raw_urls.splitlines()
    elif isinstance(raw_urls, list):
        if not all(isinstance(item, str) for item in raw_urls):
            raise APIError("urls must be a list of strings or newline-separated text", 400)
        raw_lines = []
        for item in raw_urls:
            raw_lines.extend(item.splitlines())
    else:
        raise APIError("urls must be a list of strings or newline-separated text", 400)

    cleaned_lines: list[tuple[int, str]] = []
    for line_index, line in enumerate(raw_lines):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        cleaned_lines.append((line_index, stripped))

    if len(cleaned_lines) > MAX_BULK_URLS:
        raise APIError(f"Maximum {MAX_BULK_URLS} URLs per bulk request", 400)

    if not cleaned_lines:
        return {
            "ok": True,
            "total_submitted": 0,
            "enqueued": 0,
            "duplicates_skipped": 0,
            "collections_expanded": 0,
            "invalid_count": 0,
            "errors": [],
            "review_count": 0,
            "review": [],
            "revision": _bot.queue_version,
        }

    max_items_arg, _start_arg, _end_arg, _order_arg = _parse_optional_collection_args(
        {"limit": data.get("limit")} if data.get("limit") is not None else {}
    )
    if (
        expand_collections
        and max_items_arg is not None
        and not 1 <= max_items_arg <= MAX_PLAYLIST_ITEMS_LIMIT
    ):
        raise APIError(f"Item limit must be between 1 and {MAX_PLAYLIST_ITEMS_LIMIT}", 400)
    raw_default_cap = getattr(_bot, "ytdlp_max_playlist_items", 50)
    try:
        default_col_cap = max(1, int(raw_default_cap or 50))
    except (TypeError, ValueError):
        default_col_cap = 50
    base_per_collection_cap = (
        max_items_arg if max_items_arg is not None else default_col_cap
    )

    raw_preset = data.get("preset")
    if raw_preset is not None and not isinstance(raw_preset, str):
        raise APIError("Preset must be a string", 400)
    resolved_preset = ""
    wanted_preset = (raw_preset or "").strip()
    if wanted_preset:
        available = await asyncio.to_thread(preset_utils.load_presets)
        low = wanted_preset.lower()
        if low not in available:
            raise APIError(f"Unknown preset {wanted_preset!r}", 400)
        resolved_preset = low

    explicit_fields = ["preset"] if resolved_preset else []
    owner_id = _primary_owner_id()
    errors: list[dict[str, Any]] = []
    review: list[dict[str, Any]] = []
    candidates: list[dict[str, Any]] = []
    collections_seen = 0
    collections_expanded = 0
    expanded_items_used = 0

    for index, (line_index, raw_url) in enumerate(cleaned_lines):
        try:
            validated = await resolve_and_validate_public_http_url(
                raw_url, fail_closed_on_dns_error=True
            )
            clean_url = media_registry.normalize_url_scheme(validated)
            detected = await detect_url_intake_mode(clean_url, probe_network=False)
            mode = detected.get("mode")
            if detected.get("reason") == "default_direct":
                # Unknown URLs cannot be identified from their path alone without
                # a network probe. Keep them out of the queue even when expanding.
                review.append({
                    "index": index,
                    "mode": "unknown",
                    "reason": "URL type unverified; inspect individually",
                })
                continue
            if mode == "collection":
                if not expand_collections:
                    review.append({
                        "index": index,
                        "mode": "collection",
                        "reason": "Collection requires individual review",
                    })
                    continue
                remaining_budget = MAX_BULK_EXPANDED_ITEMS - expanded_items_used
                if collections_seen >= MAX_BULK_COLLECTIONS or remaining_budget <= 0:
                    review.append({
                        "index": index,
                        "mode": "collection",
                        "reason": (
                            "Bulk collection expansion cap reached; "
                            "enqueue remaining collections separately"
                        ),
                    })
                    continue
                collections_seen += 1
                fetch_cap = min(base_per_collection_cap, remaining_budget)
                try:
                    extracted = await extract_collection(clean_url, max_items=fetch_cap)
                except (ValueError, RuntimeError, TimeoutError, OSError) as exc:
                    err_msg = str(exc) or (
                        "Collection expansion timed out"
                        if isinstance(exc, TimeoutError)
                        else "Collection expansion failed"
                    )
                    classified = media_registry.classify_media_error(err_msg)
                    errors.append({
                        "index": index,
                        "url": raw_url[:200],
                        "reason": classified["summary"][:200] or "Collection expansion failed",
                    })
                    continue
                raw_items = list(extracted.get("items") or [])[:remaining_budget]
                collection_title = str(extracted.get("title") or "").strip()[:200]
                collection_kind = str(extracted.get("kind") or "playlist")
                collection_quality = detected.get("quality") or "best"
                collection_entries: list[dict[str, Any]] = []
                for item in raw_items:
                    if not isinstance(item, dict):
                        continue
                    raw_item_url = media_registry.normalize_url_scheme(
                        str(item.get("url") or "").strip()
                    )
                    if not raw_item_url:
                        continue
                    try:
                        validated_item_url = validate_public_http_url(raw_item_url)
                    except (ValueError, APIError):
                        continue
                    norm_item_url = normalize_media_url(validated_item_url)
                    cid = str(item.get("canonical_id") or "").strip() or canonical_item_id(
                        {
                            **item,
                            "url": validated_item_url,
                            "canonical_url": norm_item_url,
                        }
                    )
                    collection_entries.append({
                        "is_collection_item": True,
                        "url": validated_item_url,
                        "canonical_url": norm_item_url,
                        "canonical_id": cid,
                        "item": item,
                        "yt_quality": collection_quality,
                        "collection_title": collection_title,
                        "collection_kind": collection_kind,
                    })
                if not collection_entries:
                    errors.append({
                        "index": index,
                        "url": raw_url[:200],
                        "reason": "No playable public video URLs found at this link.",
                    })
                    continue
                if extracted.get("truncated") or len(extracted.get("items") or ()) > remaining_budget:
                    selected = len(collection_entries)
                    explicit = max_items_arg is not None and fetch_cap == max_items_arg
                    review.append({
                        "index": index,
                        "line_index": line_index,
                        "mode": "collection",
                        "partial": True,
                        "selected": selected,
                        "partial_reason": "explicit_limit" if explicit else "budget",
                        "remaining": extracted.get("remaining") or {"start": selected + 1, "end": None},
                        "reason": f"Selected {selected} collection items. Review the remaining range.",
                    })
                expanded_items_used += len(collection_entries)
                collections_expanded += 1
                candidates.extend(collection_entries)
                continue
            url_uid = dedup_url_key(clean_url)
            candidates.append({
                "is_collection_item": False,
                "url": clean_url,
                "detected": detected,
                "url_uid": url_uid,
            })
        except APIError as exc:
            errors.append({"index": index, "url": raw_url[:200], "reason": exc.message[:200]})
        except Exception as exc:  # noqa: BLE001
            errors.append({"index": index, "url": raw_url[:200], "reason": str(exc)[:200] or "Invalid URL"})

    seen_ids: dict[str, Any] = {}
    hist_records: tuple[dict[str, Any], ...] = ()
    if not allow_duplicate and candidates:
        seen_ids, hist_records = _history_dedup_inputs()

    enqueued = 0
    duplicates_skipped = 0
    added_ids: list[str] = []
    rev = _bot.queue_version

    if candidates:
        v_val = bot_utils.get_v()
        f_val = await asyncio.to_thread(bot_utils.get_f)
        async with queue_lock:
            existing_keys = (
                set()
                if allow_duplicate
                else collect_existing_dedup_keys(
                    queue=_bot.queue,
                    queue_meta=_bot.queue_meta,
                    history_seen=seen_ids,
                    history_records=hist_records,
                    scope=scope,
                )
            )
            batch_seen: set[str] = set()
            existing_names = {
                str(item[0])
                for item in _bot.queue.values()
                if isinstance(item, (list, tuple)) and item
            }
            staged_normal: list[tuple[Any, list[Any]]] = []
            staged_meta: dict[Any, dict[str, Any]] = {}
            stamp = int(time.time() * 1000)

            for idx, cand in enumerate(candidates):
                if cand["is_collection_item"]:
                    item = cand["item"]
                    item_url = cand["url"]
                    norm_item_url = cand["canonical_url"]
                    cid = cand["canonical_id"]
                    cand_keys = entry_dedup_keys(
                        {
                            "url": item_url,
                            "canonical_url": norm_item_url,
                            "id": item.get("id") or "",
                            "extractor": item.get("extractor") or "",
                            "file_unique_id": cid,
                        }
                    )
                    if not allow_duplicate and cand_keys and (
                        (cand_keys & existing_keys) or (cand_keys & batch_seen)
                    ):
                        duplicates_skipped += 1
                        continue
                    if cand_keys:
                        batch_seen.update(cand_keys)

                    name, item_provisional = _derive_url_filename_with_flag(
                        item_url,
                        known_title=item.get("title"),
                        ext=".mkv",
                        existing_names=existing_names,
                        prefer_direct_leaf=False,
                    )
                    existing_names.add(name)

                    qid = (owner_id, f"web_{stamp}_{idx}_{secrets.token_hex(4)}")
                    while qid in _bot.queue or qid in _bot.queue_meta or qid in staged_meta:
                        qid = (owner_id, f"web_{stamp}_{idx}_{secrets.token_hex(5)}")

                    entry = [
                        name,
                        (owner_id, None),
                        (
                            v_val,
                            f_val,
                            ("yt-dlp", "None"),
                            None,
                            (True, item_url),
                        ),
                    ]
                    meta: dict[str, Any] = {
                        "source": "web",
                        "priority": 1,
                        "source_chat_id": owner_id,
                        "yt_height": cand["yt_quality"],
                        "yt_url": norm_item_url,
                        "file_unique_id": cid,
                        "explicit_fields": list(explicit_fields),
                    }
                    if item_provisional:
                        meta["name_provisional"] = True
                    if allow_duplicate:
                        meta["force_dup"] = True
                    if item.get("id"):
                        meta["yt_id"] = item["id"]
                    if item.get("extractor"):
                        meta["yt_extractor"] = item["extractor"]
                    if item.get("title"):
                        meta["yt_title"] = item["title"]
                    if item.get("uploader"):
                        meta["yt_uploader"] = item["uploader"]
                    dur = item.get("duration")
                    if (
                        isinstance(dur, (int, float))
                        and not isinstance(dur, bool)
                        and math.isfinite(dur)
                        and dur > 0
                    ):
                        meta["media_seconds"] = float(dur)
                    if cand["collection_title"] and cand["collection_kind"] != "single":
                        meta["yt_collection"] = cand["collection_title"]
                    if resolved_preset:
                        meta["preset"] = resolved_preset
                else:
                    clean_url = cand["url"]
                    detected = cand["detected"]
                    url_uid = cand["url_uid"]
                    cand_keys = entry_dedup_keys(
                        {"url": clean_url, "webpage_url": clean_url, "file_unique_id": url_uid}
                    )
                    if not allow_duplicate and url_uid and (
                        (cand_keys & existing_keys) or (cand_keys & batch_seen)
                    ):
                        duplicates_skipped += 1
                        continue
                    if url_uid:
                        batch_seen.update(cand_keys)

                    yt_enabled = bool(detected.get("yt"))
                    name, name_is_provisional = _derive_url_filename_with_flag(
                        clean_url,
                        ext=".mkv",
                        existing_names=existing_names,
                        prefer_direct_leaf=not yt_enabled,
                    )
                    existing_names.add(name)

                    qid = (owner_id, f"web_{stamp}_{idx}_{secrets.token_hex(4)}")
                    while qid in _bot.queue or qid in _bot.queue_meta or qid in staged_meta:
                        qid = (owner_id, f"web_{stamp}_{idx}_{secrets.token_hex(5)}")

                    entry = [
                        name,
                        (owner_id, None),
                        (
                            v_val,
                            f_val,
                            ("yt-dlp" if yt_enabled else "aria2", "None"),
                            None,
                            (True, clean_url),
                        ),
                    ]
                    meta = {
                        "source": "web",
                        "priority": 1,
                        "source_chat_id": owner_id,
                        "explicit_fields": list(explicit_fields),
                    }
                    if name_is_provisional:
                        meta["name_provisional"] = True
                    if url_uid:
                        meta["file_unique_id"] = url_uid
                    if allow_duplicate:
                        meta["force_dup"] = True
                    if yt_enabled:
                        meta["yt_height"] = detected.get("quality") or "best"
                        meta["yt_url"] = normalize_media_url(clean_url)
                    if resolved_preset:
                        meta["preset"] = resolved_preset

                staged_normal.append((qid, entry))
                staged_meta[qid] = meta
                added_ids.append(identity_fn(qid))

            if staged_normal:
                before = QueueSnapshot()
                _bot.queue_meta.update(staged_meta)
                from bot.workers.handlers import queue as queue_facade
                from bot.workers.handlers.queue_enqueue import _batch_insert_queue_items

                _batch_insert_queue_items(
                    _bot.queue, {1: staged_normal}, _bot.queue_meta, queue_facade
                )
                bump_queue_version()
                if not await before.persist(save_fn):
                    raise web.HTTPServiceUnavailable()
                enqueued = len(staged_normal)
                try:
                    queue_facade.sync_active_queue_uids()
                except (AttributeError, KeyError, RuntimeError, TypeError, ValueError) as exc:
                    LOGS.debug("[intake] Failed to sync active queue UIDs after bulk enqueue: %s", exc)
            rev = _bot.queue_version

    return {
        "ok": True,
        "total_submitted": len(cleaned_lines),
        "enqueued": enqueued,
        "duplicates_skipped": duplicates_skipped,
        "collections_expanded": collections_expanded,
        "invalid_count": len(errors),
        "errors": errors,
        "review_count": len(review),
        "review": review,
        "ids": added_ids,
        "revision": rev,
    }


def _parse_filter_expr(raw: Any) -> list[list[str]]:
    if raw is None:
        return []
    if not isinstance(raw, str):
        raise APIError("Filter expression must be a string", 400)
    text = raw.strip()
    if not text or text.casefold() in ("off", "disable"):
        return []
    groups: list[list[str]] = []
    for chunk in text.split("|"):
        alts = [part.strip() for part in chunk.split(" or ") if part.strip()]
        if alts:
            groups.append(alts)
    return groups


def _format_filter_expr(groups: Any) -> str:
    if not isinstance(groups, list) or not groups:
        return ""
    parts = []
    for grp in groups:
        if isinstance(grp, list) and grp:
            parts.append(" or ".join(str(x) for x in grp))
    return " | ".join(parts)


def _extract_command_preset(cmd: str) -> str | None:
    try:
        tokens = shlex.split(cmd or "")
    except ValueError:
        tokens = (cmd or "").split()
    for idx, tok in enumerate(tokens):
        if tok == "-pre" and idx + 1 < len(tokens):
            return tokens[idx + 1].strip() or None
        if tok.startswith("-pre="):
            return tok.split("=", 1)[1].strip() or None
    return None


def _serialize_rss_feed(title: str, data: dict[str, Any]) -> dict[str, Any]:
    cmd = str(data.get("command") or "/l")
    # Legacy subscriptions may store a scalar chat or chat:topic route.
    # The sender accepts both scalar and list forms; project them as a list.
    raw_chat = data.get("chat") or [None]
    chats = list(raw_chat) if isinstance(raw_chat, (list, tuple)) else [raw_chat]
    return {
        "title": title,
        "link": str(data.get("link") or ""),
        "last_feed": str(data.get("last_feed") or ""),
        "last_title": str(data.get("last_title") or ""),
        "command": cmd,
        "preset": _extract_command_preset(cmd),
        "direct": bool(data.get("direct", True)),
        "paused": bool(data.get("paused", False)),
        "inf": _format_filter_expr(data.get("inf")),
        "exf": _format_filter_expr(data.get("exf")),
        "chat": chats,
    }


def _rss_check_running() -> bool:
    return rss_utils.rss_poll_running() or bool(_rss_check_task is not None and not _rss_check_task.done())


async def rss_snapshot() -> dict[str, Any]:
    async with rss_dict_lock:
        items = [
            _serialize_rss_feed(title, dict(data or {}))
            for title, data in (_bot.rss_dict or {}).items()
        ]
    rss_chat = str(getattr(conf, "RSS_CHAT", "") or "").strip()
    return {
        "total": len(items),
        "running": _rss_check_running(),
        "rss_chat_configured": bool(rss_chat and rss_chat != "0"),
        "presets": list(await asyncio.to_thread(preset_utils.load_presets)),
        "items": items,
    }


async def rss_action(action: str, data: dict[str, Any]) -> dict[str, Any]:
    global _rss_check_task

    if action == "add":
        raw_title = data.get("title")
        if not isinstance(raw_title, str) or not raw_title.strip():
            raise APIError("Feed title is required", 400)
        title = raw_title.strip()
        if len(title) > 80 or any(ord(ch) < 32 for ch in title):
            raise APIError("Feed title must be 1-80 printable characters", 400)

        clean_url = await resolve_and_validate_public_http_url(
            data.get("url") or data.get("link"), fail_closed_on_dns_error=True
        )

        raw_cmd = data.get("command")
        if raw_cmd is None or (isinstance(raw_cmd, str) and not raw_cmd.strip()):
            cmd = "/l"
        elif isinstance(raw_cmd, str):
            cmd = raw_cmd.strip()
            head = cmd.split(maxsplit=1)[0].lower()
            if head not in _ALLOWED_RSS_COMMANDS:
                raise APIError(
                    "Command must start with /l, /leech, /ql, or /qbleech", 400
                )
        else:
            raise APIError("Command must be a string", 400)

        raw_preset = data.get("preset")
        if raw_preset is not None and not isinstance(raw_preset, str):
            raise APIError("Preset must be a string", 400)
        wanted_pre = (raw_preset or "").strip()
        if wanted_pre:
            available = await asyncio.to_thread(preset_utils.load_presets)
            low = wanted_pre.lower()
            if low not in available:
                raise APIError(f"Unknown preset {wanted_pre!r}", 400)
            if _extract_command_preset(cmd) is None:
                cmd = f"{cmd} -pre {low}"

        inf_lists = _parse_filter_expr(data.get("inf"))
        exf_lists = _parse_filter_expr(data.get("exf"))
        paused = bool(data.get("paused", False))
        direct = bool(
            data["direct"]
            if isinstance(data.get("direct"), bool)
            else getattr(conf, "RSS_DIRECT", True)
        )

        entry = {
            "link": clean_url,
            "last_feed": "",
            "last_title": "",
            "chat": [None],
            "command": cmd,
            "direct": direct,
            "inf": inf_lists,
            "exf": exf_lists,
            "paused": paused,
            "init_cursor_only": True,
            "allow_rss_spam": False,
        }

        async with rss_dict_lock:
            if title in _bot.rss_dict:
                raise APIError(f"RSS feed {title!r} already exists", 409)
            if not await rss_utils.persist_rss_locked(title, entry, db_utils.save2db2):
                raise web.HTTPServiceUnavailable()
        if not paused:
            _resume_rss_scheduler()
        return {"ok": True, "title": title, "feed": _serialize_rss_feed(title, entry)}

    if action == "delete":
        if data.get("confirm") is not True:
            raise APIError("Confirmation required", 400)
        raw_title = data.get("title")
        if not isinstance(raw_title, str) or not raw_title.strip():
            raise APIError("Feed title is required", 400)
        title = raw_title.strip()
        async with rss_dict_lock:
            if title not in _bot.rss_dict:
                raise APIError(f"RSS feed {title!r} not found", 404)
            if not await rss_utils.persist_rss_locked(title, None, db_utils.save2db2):
                raise web.HTTPServiceUnavailable()
        return {"ok": True, "title": title}

    if action == "toggle":
        raw_title = data.get("title")
        if not isinstance(raw_title, str) or not raw_title.strip():
            raise APIError("Feed title is required", 400)
        title = raw_title.strip()
        explicit_paused = data.get("paused")
        if explicit_paused is not None and not isinstance(explicit_paused, bool):
            raise APIError("'paused' must be a boolean", 400)
        async with rss_dict_lock:
            feed = _bot.rss_dict.get(title)
            if feed is None:
                raise APIError(f"RSS feed {title!r} not found", 404)
            new_paused = (
                explicit_paused
                if explicit_paused is not None
                else not bool(feed.get("paused", False))
            )
            # An idempotent request must preserve the in-flight poll's feed identity.
            # Otherwise a redundant Resume can invalidate its successful delivery cursor.
            if new_paused != bool(feed.get("paused", False)) and not await rss_utils.persist_rss_locked(
                title, dict(feed, paused=new_paused), db_utils.save2db2
            ):
                raise web.HTTPServiceUnavailable()
        if not new_paused:
            _resume_rss_scheduler()
        return {"ok": True, "title": title, "paused": new_paused}

    if action == "check":
        already_running = {"ok": True, "started": False, "running": True,
                           "message": "RSS check is already running"}
        if _rss_check_running():
            return already_running
        async with rss_dict_lock:
            has_feeds = bool(_bot.rss_dict)
        # Another manual or scheduled poll may have started during the lock wait.
        if _rss_check_running():
            return already_running
        if not has_feeds:
            return {
                "ok": True,
                "started": False,
                "running": False,
                "message": "No RSS feeds configured",
            }
        rss_chat = str(getattr(conf, "RSS_CHAT", "") or "").strip()
        if not rss_chat or rss_chat == "0":
            raise APIError("RSS_CHAT is not configured", 400)

        async def _run_poll() -> None:
            global _rss_check_task
            try:
                await rss_utils.rss_monitor()
            except Exception as exc:  # noqa: BLE001
                LOGS.warning("[WebRSS] Manual RSS poll failed: %s", exc)
            finally:
                if _rss_check_task is asyncio.current_task():
                    _rss_check_task = None

        _rss_check_task = bot_utils.track_background_task(
            _run_poll(), name="web_rss_check"
        )
        return {"ok": True, "started": True, "running": True}

    raise web.HTTPNotFound()


async def probe_url(data):
    """Inspect bounded local ranges. Never let ffprobe follow remote redirects or playlists."""
    import shutil
    import tempfile

    import aiofiles
    import aiohttp

    from bot.utils.file_io import file_io
    from bot.utils.media_profile import build_media_inspection, inspect_local_media
    from bot.utils.public_http import request

    url = await resolve_and_validate_public_http_url(data.get("url"), fail_closed_on_dns_error=True)
    explicit_yt = "yt" in data
    if explicit_yt and type(data.get("yt")) is not bool:
        raise APIError("Invalid extractor option", 400)
    from bot.utils import media_registry
    from bot.utils.ytdlp_utils import (
        extract_collection,
        looks_like_collection_url,
        partition_duplicates,
    )

    use_yt = bool(data.get("yt")) if explicit_yt else False
    if not explicit_yt:
        detected = await detect_url_intake_mode(url)
        use_yt = bool(detected["yt"])
    if use_yt or looks_like_collection_url(url):
        max_items, start, end, order = _parse_optional_collection_args(data)
        try:
            extracted = await extract_collection(
                url,
                max_items=max_items,
                start=start,
                end=end,
                order=order,
            )
        except (ValueError, RuntimeError) as exc:
            classified = media_registry.classify_media_error(str(exc))
            raise APIError(classified["summary"], 400) from exc
        seen_ids, hist_records = _history_dedup_inputs()
        async with queue_lock:
            fresh, skipped = partition_duplicates(
                extracted["items"],
                _bot.queue,
                _bot.queue_meta,
                seen_ids,
                hist_records,
            )
        return {
            "ok": True,
            "detected_mode": extracted["kind"],
            "collection": {
                "kind": extracted["kind"],
                "title": extracted["title"],
                "uploader": extracted["uploader"],
                "extractor": extracted["extractor"],
                "total_discovered": extracted["total_discovered"],
                "selected": extracted.get("selected", len(extracted["items"])),
                "new_count": len(fresh),
                "duplicate_count": len(skipped),
                "truncated": extracted["truncated"],
                "sample": [
                    {
                        "title": item["title"],
                        "duration": item["duration"],
                        "url": item["canonical_url"],
                    }
                    for item in fresh[:5]
                ],
            },
        }
    limit = 8 << 20
    reserve = int(float(conf.DISK_MIN_FREE_GB or 0) * (1 << 30))
    if (await asyncio.to_thread(shutil.disk_usage, ".")).free < reserve + 2 * limit:
        raise APIError("Insufficient free space for inspection", 503)
    directory = None

    def create_owned_directory():
        nonlocal directory
        directory = tempfile.mkdtemp(dir=".")

    try:
        # A cancelled to_thread can still create the directory after the
        # await finishes. Keep ownership through the creation and cleanup.
        await file_io(create_owned_directory)
        path = posixpath.join(directory, "probe.media")
        probe_cd = ""
        async with asyncio.timeout(30), aiofiles.open(path, "wb") as file:
            start = 0
            for _ in range(2):
                headers = {"Range": f"bytes={start}-{start + limit - 1}", "Accept-Encoding": "identity"}
                async with request("GET", url, headers=headers) as response:
                    if response.status not in (200, 206) or (start and response.status != 206):
                        raise APIError("Media range unavailable")
                    if not probe_cd:
                        probe_cd = str(response.headers.get("Content-Disposition") or "").strip()
                    # Content-Range offsets are remote only. Append at most two bounded chunks.
                    left = limit
                    async for chunk in response.content.iter_chunked(131072):
                        await file.write(chunk[:left])
                        left -= len(chunk)
                        if left <= 0:
                            break
                    total = response.headers.get("Content-Range", "").split("/")[-1]
                    if start or not total.isdigit() or not limit < int(total) <= 1 << 40:
                        break
                    start = max(limit, int(total) - limit)
        profile = await inspect_local_media(path)
        report = await build_media_inspection(
            path,
            filename=_derive_url_filename(url, content_disposition=probe_cd or None),
            profile=profile,
        )
        return {"ok": True, "detected_mode": "direct", "inspection": report}
    except (TimeoutError, aiohttp.ClientError, ValueError) as exc:
        raise APIError("Media probe failed") from exc
    finally:
        if directory is not None:
            await file_io(shutil.rmtree, directory, ignore_errors=True)


AUX_LIMIT = 5 * 1024 * 1024


def torrent_magnet(data):
    """Read metainfo without passing untrusted tracker/web seed URLs to RPC."""
    import hashlib

    if not data.startswith(b"d") or not data.endswith(b"e"):
        raise ValueError("Invalid torrent")
    pos = 0
    info = None
    nodes = 0

    def parse(depth=0):
        nonlocal pos, info, nodes
        nodes += 1
        if depth > 40 or nodes > 100000 or pos >= len(data):
            raise ValueError
        tag = data[pos : pos + 1]
        if tag in (b"d", b"l"):
            pos += 1
            while data[pos : pos + 1] != b"e":
                if tag == b"d":
                    key = parse(depth + 1)
                    if not isinstance(key, bytes):
                        raise ValueError
                    if depth == 0 and key == b"info":
                        start = pos
                        if info or data[pos : pos + 1] != b"d":
                            raise ValueError
                        parse(depth + 1)
                        info = data[start:pos]
                        continue
                parse(depth + 1)
            pos += 1
        elif tag == b"i":
            end = data.index(b"e", pos + 1, pos + 32)
            int(data[pos + 1 : end])
            pos = end + 1
        else:
            end = data.index(b":", pos, pos + 10)
            length = data[pos:end]
            if not length.isdigit():
                raise ValueError
            pos = end + 1 + int(length)
            if pos > len(data):
                raise ValueError
            return data[end + 1 : pos]

    parse()
    if pos != len(data) or not info or len(info) <= 2:
        raise ValueError
    return (
        "magnet:?xt=urn:btih:" + hashlib.sha1(info, usedforsecurity=False).hexdigest()
    )


def torrent_backend():
    from bot.workers.downloaders.dl_helpers import get_qbclient

    if bot_utils.get_aria2():
        return "aria2"
    try:
        client = get_qbclient()
        client.auth_log_in()
        return "qbit"
    except Exception as exc:
        raise APIError("Torrent backend unavailable", 503) from exc


async def enqueue_torrent(filename, data):
    from . import api

    uri = await asyncio.to_thread(torrent_magnet, data)
    backend = await asyncio.to_thread(torrent_backend)
    owner = _primary_owner_id()
    key = (owner, "web_" + secrets.token_hex(12))
    name = os_utils.sanitize_filename(filename[:-8], default="torrent")
    entry = [
        name,
        (owner, None),
        (
            bot_utils.get_v(),
            await asyncio.to_thread(bot_utils.get_f),
            (backend, "None"),
            None,
            (True, uri),
        ),
    ]
    async with queue_lock:
        before = QueueSnapshot()
        _insert_normal_job(key, entry, {"source": "web", "source_chat_id": owner, "priority": 1})
        if not await before.persist(api.save2db):
            raise web.HTTPServiceUnavailable()
        return {"ok": True, "id": api.identity(key), "revision": _bot.queue_version}


def _valid_subtitle(data, ext):
    text = data.decode("utf-8-sig").strip()
    if not text or re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", text):
        return False
    if ext in (".ass", ".ssa"):
        return bool(re.search(r"(?im)^\[Script Info\][ \t]*\r?$", text))
    if ext == ".vtt":
        return bool(re.match(r"WEBVTT(?:\s|$)", text))
    timestamp = r"\d{1,3}:[0-5]\d:[0-5]\d[,.]\d{1,3}"
    return bool(re.search(rf"(?m)^[ \t]*{timestamp}[ \t]*-->[ \t]*{timestamp}", text))


async def attach_subtitle(fields, ext, data):
    import uuid

    from bot.utils import web_subs

    from . import api

    mode = fields.get("mode", "softsub")
    if mode not in ("softsub", "hardsub"):
        raise web.HTTPBadRequest()
    if not await asyncio.to_thread(_valid_subtitle, data, ext):
        raise web.HTTPBadRequest()
    path = f"{web_subs.ROOT}/{uuid.uuid4().hex}{ext}"
    async with queue_lock:
        key = api.pending_key(
            fields.get("job_id"), int(fields.get("revision", _bot.queue_version))
        )
        before = QueueSnapshot()
        old = _bot.queue_meta.get(key) or {}
        meta = dict(old, web_subtitle=path, subtitle_mode=mode)
        task = asyncio.create_task(asyncio.to_thread(web_subs.store, path, data))
        try:
            await asyncio.shield(task)
            _bot.queue_meta[key] = meta
            bump_queue_version()
            if not await before.persist(api.save2db):
                raise web.HTTPServiceUnavailable()
        except (Exception, asyncio.CancelledError):
            await asyncio.gather(task, return_exceptions=True)
            await asyncio.to_thread(web_subs.discard, meta)
            raise
        await asyncio.to_thread(web_subs.discard, old)
        return {"ok": True, "revision": _bot.queue_version}


async def upload_aux(request):
    if request.content_type != "multipart/form-data" or request.headers.get(
        "Content-Encoding"
    ):
        raise web.HTTPUnsupportedMediaType()
    if _bot.shutting_down:
        raise web.HTTPServiceUnavailable()
    if (request.content_length or 0) > AUX_LIMIT + 32768:
        raise web.HTTPRequestEntityTooLarge(
            max_size=AUX_LIMIT, actual_size=request.content_length
        )
    reader = await request.clone(client_max_size=AUX_LIMIT + 32768).multipart()
    fields = {}
    filename = None
    async for part in reader:
        if (
            not hasattr(part, "filename")
            or part.name not in ("file", "job_id", "mode", "revision")
            or part.name in fields
        ):
            raise web.HTTPBadRequest()
        limit = AUX_LIMIT if part.name == "file" else 256
        buf = bytearray()
        while chunk := await part.read_chunk(65536):
            buf.extend(chunk)
            if len(buf) > limit:
                raise web.HTTPRequestEntityTooLarge(
                    max_size=limit, actual_size=len(buf)
                )
        if part.name == "file":
            filename = part.filename
            fields["file"] = bytes(buf)
        else:
            fields[part.name] = buf.decode()
    if not filename or not fields.get("file"):
        raise web.HTTPBadRequest()
    ext = posixpath.splitext(filename)[1].lower()
    if ext == ".torrent":
        result = await enqueue_torrent(filename, fields["file"])
    elif ext in (".srt", ".ass", ".ssa", ".vtt"):
        result = await attach_subtitle(fields, ext, fields["file"])
    else:
        raise web.HTTPUnsupportedMediaType()
    return web.json_response(result)
