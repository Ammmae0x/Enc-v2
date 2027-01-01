"""Safe, non-fetching display of an original public URL in a delivery result."""
from __future__ import annotations

from collections.abc import Mapping
import ipaddress
import re
import socket
from urllib.parse import parse_qsl, unquote, urlsplit

# These are public media identifiers/playback selectors, not authorization fields.
# Unknown query keys are deliberately omitted rather than publishing a possibly
# signed download/capability URL or stripping a key and leaving a broken link.
_PUBLIC_QUERY_KEYS = frozenset({
    "v", "list", "index", "t", "start", "end", "id", "video", "video_id",
    "viewkey", "view_key", "p", "post_id", "story_fbid", "fbid", "episode",
    "season", "quality", "lang", "feature", "si", "ref", "dl", "download", "raw",
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
})
_PRIVATE_SUFFIXES = (".localhost", ".local", ".internal", ".lan", ".home", ".test", ".invalid", ".onion", ".localdomain")
_SECRET_PATH_SEGMENTS = frozenset({
    "token", "auth", "authorization", "credential", "credentials", "secret",
    "session", "signature", "password", "apikey", "api-key", "api_key", "cookie",
    "access_token", "refresh_token", "auth_token", "api_token", "session_id", "sessionid",
    "jsessionid", "x-amz-credential", "x-amz-signature", "x-goog-signature", "awsaccesskeyid",
})
_DOMAIN_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z", re.ASCII)
_ENCODED_OCTET = re.compile(r"%[0-9a-fA-F]{2}")
_BAD_ESCAPE = re.compile(r"%(?![0-9a-fA-F]{2})")
_EMBEDDED_SECRET = re.compile(
    r"(?:^|[&;/?#])(?:" + "|".join(sorted(map(re.escape, _SECRET_PATH_SEGMENTS))) + r")=",
    re.IGNORECASE,
)


def _unsafe_text(value: str) -> bool:
    return any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in value) or "\\" in value


def _public_host(host: str) -> bool:
    host = host.lower().rstrip(".")
    if not host or any(ord(ch) > 127 for ch in host) or host.endswith(_PRIVATE_SUFFIXES):
        return False
    try:
        ip = ipaddress.ip_address(host)
        return ip.is_global and not ip.is_multicast and not ip.is_reserved
    except ValueError:
        pass
    # Browser-compatible alternate IPv4 literals must not masquerade as a domain.
    try:
        ip = ipaddress.IPv4Address(socket.inet_aton(host))
        return ip.is_global and not ip.is_multicast and not ip.is_reserved
    except OSError:
        pass
    labels = host.split(".")
    return len(labels) >= 2 and len(host) <= 253 and all(_DOMAIN_LABEL.fullmatch(label) for label in labels) and not labels[-1].isdecimal()


def safe_public_result_url(raw: object) -> str | None:
    """Return the unchanged original URL, or no link if it may expose access credentials.

    This is display-only: no resolving hosts, fetching URLs, redirects, or
    releasing credentials. The downloader's existing SSRF policy is unchanged.
    """
    if not isinstance(raw, str) or not raw or len(raw) > 2048 or _unsafe_text(raw) or _BAD_ESCAPE.search(raw):
        return None
    try:
        parsed = urlsplit(raw)
        if (parsed.scheme not in ("https", "http") or not parsed.hostname
                or parsed.username is not None or parsed.password is not None or "@" in parsed.netloc
                or not _public_host(parsed.hostname) or parsed.fragment):
            return None
        _ = parsed.port
        path = unquote(parsed.path, errors="strict")
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in path) or "\\" in path or _ENCODED_OCTET.search(path):
            return None
        # Matrix parameters can carry session IDs just as query parameters do.
        # Do not publish ambiguous double-encoded paths or known secret segments.
        if any(
            part.casefold().split("=", 1)[0].split(":", 1)[0] in _SECRET_PATH_SEGMENTS
            for part in re.split(r"[/;]", path)
        ):
            return None
        for key, value in parse_qsl(parsed.query, keep_blank_values=True, strict_parsing=True,
                                    max_num_fields=32, errors="strict"):
            if (key.casefold() not in _PUBLIC_QUERY_KEYS or len(value) > 256
                    or any(ord(ch) < 32 or ord(ch) == 127 for ch in value)
                    or "://" in value or "\\" in value
                    or _ENCODED_OCTET.search(value) or _EMBEDDED_SECRET.search(value)):
                return None
    except (ValueError, UnicodeError):
        return None
    return raw


def result_source_url(job_val: object, meta: Mapping | None = None) -> str | None:
    """Read only this job's frozen public enqueue identity; authorized pages stay private."""
    from bot.utils.source_session_manager import is_queue_meta_auth_required

    # Authorized jobs can carry private page identifiers even when their URL
    # has no obvious token. The immutable overlap snapshot is a MappingProxy.
    # Any source-auth marker (including malformed/restored partial metadata)
    # suppresses the link rather than publishing authenticated source identity.
    if is_queue_meta_auth_required(meta):
        return None
    try:
        options = job_val[2]
        raw = options[4][1]
        mode = options[2][0]
    except (IndexError, KeyError, TypeError):
        return None
    if not isinstance(raw, str) or not raw.lower().startswith(("https://", "http://")):
        return None
    # Collections store the selected item's canonical page separately from the
    # extractor URL. Prefer it to a direct CDN link, never the collection root.
    if mode in ("yt-dlp", "yt_dlp", "ytdlp") and isinstance(meta, Mapping) and meta.get("yt_url"):
        raw = meta["yt_url"]
    return safe_public_result_url(raw)
