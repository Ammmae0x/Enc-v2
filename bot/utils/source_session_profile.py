"""Experimental exact-origin cookie profile validator for offline security tests.

Not wired to URL intake or the dashboard. A future authorized-only transport
would need to enforce the scope at final request dispatch and preserve public
source eligibility, SSRF, TLS, and isolated-worker policies.
"""

from __future__ import annotations

import re
from urllib.parse import urlsplit

MAX_PROFILE_BYTES = 32 * 1024
MAX_PROFILE_RECORDS = 64
MAX_PROFILE_TTL = 3600
MAX_COOKIE_HEADER_BYTES = 8192

_HOST = re.compile(r"(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?\Z", re.ASCII)
_NAME = re.compile(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+\Z", re.ASCII)
_VALUE = re.compile(r"[\x21\x23-\x2b\x2d-\x3a\x3c-\x5b\x5d-\x7e]*\Z", re.ASCII)
_PATH = re.compile(r"/[\x21-\x3a\x3c-\x7e]*\Z", re.ASCII)


class ProfileRejected(ValueError):
    """A deliberately generic validation failure; never include raw input."""


def _origin_host(url: str) -> str | None:
    # Require an unambiguous, canonical HTTPS origin at the default port.
    # Never rely on this check alone for DNS/IP authorization.
    if (
        not isinstance(url, str)
        or "\\" in url
        or any(ord(c) < 33 or ord(c) > 126 for c in url)
    ):
        return None
    try:
        parts = urlsplit(url)
        if (
            parts.scheme != "https"
            or parts.username is not None
            or parts.password is not None
            or parts.port not in (None, 443)
            or not parts.hostname
        ):
            return None
    except ValueError:
        return None
    host = parts.hostname
    if (
        not _HOST.fullmatch(host)
        or host.endswith((".local", ".localhost", ".internal", ".invalid"))
        or parts.netloc not in (host, host + ":443")
    ):
        return None
    return host


def _valid_time(value) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and 0 <= value <= 10**12
    )


def _path_matches(cookie: str, request: str) -> bool:
    return request == cookie or (
        request.startswith(cookie)
        and (cookie.endswith("/") or request[len(cookie):].startswith("/"))
    )


class ExactOriginProfile:
    """Short-lived in-memory value object, never an audit/backup/queue record."""

    __slots__ = ("__host", "__created", "__expires", "__records")

    def __init__(self, host, created, expiry, records):
        self.__host = host
        self.__created = created
        self.__expires = expiry
        self.__records = tuple(records)

    def __reduce__(self):
        raise TypeError("Session profiles are not serializable")

    def cookie_header_for(self, url: str, *, now: float) -> str | None:
        """Return a Cookie value only for a matching final HTTPS request.

        The caller must never log this value or forward it from a previous
        request; it must rebuild from the profile at each final dispatch.
        """
        if (
            not _valid_time(now)
            or now < self.__created
            or now >= self.__expires
            or _origin_host(url) != self.__host
        ):
            return None
        path = urlsplit(url).path or "/"
        records = (
            (name, value)
            for cookie_path, name, value, expiry in self.__records
            if now < expiry and _path_matches(cookie_path, path)
        )
        return "; ".join(f"{name}={value}" for name, value in records) or None


    def request_headers_for(
        self, url: str, *, now: float, byte_range: tuple[int, int] | None = None
    ) -> dict[str, str] | None:
        """Prototype final-dispatch projection; no inherited header input.

        Return None for a destination without a live, matching cookie: the
        future credential-bearing transport must reject it rather than follow
        a cross-origin redirect with any prior request's headers. Only a
        structured byte range may be added to these freshly built headers.
        """
        value = self.cookie_header_for(url, now=now)
        if value is None:
            return None
        headers = {"Cookie": value, "Accept-Encoding": "identity"}
        if byte_range is not None:
            if (
                not isinstance(byte_range, tuple)
                or len(byte_range) != 2
                or any(type(n) is not int for n in byte_range)
                or not 0 <= byte_range[0] <= byte_range[1] < 2**63
            ):
                return None
            headers["Range"] = f"bytes={byte_range[0]}-{byte_range[1]}"
        return headers


def parse_exact_origin_profile(
    source_origin: str, payload: bytes, *, now: float, expires_at: float
) -> ExactOriginProfile:
    """Validate a tiny Netscape export without doing network or filesystem I/O.

    Only exact host-only, Secure cookies are accepted; broader exports fail
    closed rather than silently dropping or rewriting security attributes.
    Session cookies (expiry 0) are bounded by the explicit profile expiry.
    """
    host = _origin_host(source_origin)
    if host is None or source_origin not in (f"https://{host}", f"https://{host}:443"):
        raise ProfileRejected("An exact HTTPS source origin is required")
    if (
        not _valid_time(now)
        or not _valid_time(expires_at)
        or not now < expires_at <= now + MAX_PROFILE_TTL
    ):
        raise ProfileRejected("A short explicit profile expiry is required")
    if not isinstance(payload, bytes) or not 0 < len(payload) <= MAX_PROFILE_BYTES:
        raise ProfileRejected("Cookie file exceeds the profile size bound")
    try:
        decoded = payload.decode("ascii")
        if any(ord(c) < 32 and c not in "\t\r\n" for c in decoded) or "\x7f" in decoded:
            raise ProfileRejected("Invalid cookie file characters")
        lines = [line.removesuffix("\r") for line in decoded.split("\n")]
    except UnicodeDecodeError:
        raise ProfileRejected("Expected an ASCII Netscape cookie file") from None
    if not lines or lines[0] not in (
        "# Netscape HTTP Cookie File",
        "# HTTP Cookie File",
    ):
        raise ProfileRejected("Expected a Netscape cookie file header")
    records = []
    seen = set()
    header_size = 0
    for row in lines[1:]:
        if not row or (row.startswith("#") and not row.startswith("#HttpOnly_")):
            continue
        if row.startswith("#HttpOnly_"):
            row = row.removeprefix("#HttpOnly_")
        parts = row.split("\t")
        if len(parts) != 7:
            raise ProfileRejected("Invalid cookie record")
        domain, subdomains, path, secure, expiry, name, value = parts
        if (
            domain != host
            or subdomains != "FALSE"
            or secure != "TRUE"
            or not _PATH.fullmatch(path)
            or not _NAME.fullmatch(name)
            or not _VALUE.fullmatch(value)
            or not expiry.isascii()
            or not expiry.isdigit()
            or len(expiry) > 12
        ):
            raise ProfileRejected("Cookie record exceeds the exact origin scope")
        if (path, name) in seen or len(records) >= MAX_PROFILE_RECORDS:
            raise ProfileRejected("Duplicate or excessive cookie records")
        seen.add((path, name))
        deadline = int(expiry)
        if deadline and deadline <= now:
            raise ProfileRejected("Expired cookie record")
        header_size += len(name) + len(value) + 3
        if header_size > MAX_COOKIE_HEADER_BYTES:
            raise ProfileRejected("Cookie header exceeds its size bound")
        records.append((path, name, value, min(deadline or expires_at, expires_at)))
    if not records:
        raise ProfileRejected("Cookie file has no usable records")
    records.sort(key=lambda rec: -len(rec[0]))
    return ExactOriginProfile(host, now, expires_at, records)
