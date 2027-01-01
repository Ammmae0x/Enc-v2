"""Guard redirects and the addresses actually returned to the HTTP connector."""

import asyncio
import ipaddress
from contextlib import asynccontextmanager
from urllib.parse import urljoin, urlsplit

import aiohttp

from bot.web.intake import _is_forbidden_ip, resolve_and_validate_public_http_url

_SENSITIVE_REDIRECT_HEADERS = frozenset(
    {
        "authorization",
        "cookie",
        "x-api-key",
        "proxy-authorization",
        "x-csrf-token",
        "x-xsrf-token",
        "x-website-token",
    }
)
_session: aiohttp.ClientSession | None = None
_session_key: tuple[asyncio.AbstractEventLoop, object] | None = None


def _origin_tuple(url: str) -> tuple[str, str, int]:
    parts = urlsplit(url)
    scheme = (parts.scheme or "").lower()
    host = (parts.hostname or "").lower().rstrip(".")
    port = parts.port or (443 if scheme == "https" else 80)
    return scheme, host, port


def _strip_sensitive_headers(req_kwargs: dict) -> dict:
    headers = req_kwargs.get("headers")
    if not headers:
        return req_kwargs
    items = headers.items() if hasattr(headers, "items") else headers
    filtered = {k: v for k, v in items if str(k).lower() not in _SENSITIVE_REDIRECT_HEADERS}
    updated = dict(req_kwargs)
    updated["headers"] = filtered
    return updated


class PublicResolver(aiohttp.ThreadedResolver):
    async def resolve(self, *args, **kwargs):
        records = await super().resolve(*args, **kwargs)
        if not records or any(
            _is_forbidden_ip(ipaddress.ip_address(r["host"])) for r in records
        ):
            raise OSError("Unsafe destination address")
        return records


async def _get_public_session() -> aiohttp.ClientSession:
    global _session, _session_key
    loop = asyncio.get_running_loop()
    key = (loop, PublicResolver, aiohttp.ClientSession)
    if (
        _session is not None
        and not getattr(_session, "closed", True)
        and _session_key == key
    ):
        return _session
    old_sess, old_key = _session, _session_key
    connector = aiohttp.TCPConnector(
        resolver=PublicResolver(),
        use_dns_cache=False,
        limit=16,
        limit_per_host=4,
        keepalive_timeout=30,
    )
    new_sess = aiohttp.ClientSession(
        connector=connector,
        cookie_jar=aiohttp.DummyCookieJar(),
        auto_decompress=False,
    )
    _session = new_sess
    _session_key = key
    if (
        old_sess is not None
        and not getattr(old_sess, "closed", True)
        and callable(getattr(old_sess, "close", None))
        and old_key
        and old_key[0] is loop
    ):
        try:
            await old_sess.close()
        except Exception:
            pass
    return new_sess


async def close_public_http_session() -> None:
    """Cleanly close the shared SSRF-guarded keep-alive session on shutdown or loop teardown."""
    global _session, _session_key
    sess = _session
    _session = None
    _session_key = None
    if (
        sess is not None
        and not getattr(sess, "closed", True)
        and callable(getattr(sess, "close", None))
    ):
        try:
            await sess.close()
        except Exception:
            pass


@asynccontextmanager
async def request(method, url, *, timeout=10, **kwargs):
    session = await _get_public_session()
    req_kwargs = dict(kwargs)
    if "timeout" not in req_kwargs:
        req_kwargs["timeout"] = aiohttp.ClientTimeout(total=timeout)
    for _ in range(5):
        url = await resolve_and_validate_public_http_url(
            url, fail_closed_on_dns_error=True
        )
        async with session.request(
            method, url, allow_redirects=False, **req_kwargs
        ) as response:
            if response.status not in (301, 302, 303, 307, 308):
                yield response
                return
            location = response.headers.get("Location")
            if not location:
                raise ValueError("Missing redirect target")
            next_url = urljoin(url, location)
            if method.upper() not in ("GET", "HEAD"):
                await resolve_and_validate_public_http_url(
                    next_url, fail_closed_on_dns_error=True
                )
                yield response
                return
            if _origin_tuple(next_url) != _origin_tuple(url):
                req_kwargs = _strip_sensitive_headers(req_kwargs)
            url = next_url
    raise ValueError("Too many redirects")
