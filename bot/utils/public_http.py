"""Guard redirects and the addresses actually returned to the HTTP connector."""

import ipaddress
from contextlib import asynccontextmanager
from urllib.parse import urljoin, urlsplit

import aiohttp

from bot.web.intake import _is_forbidden_ip, resolve_and_validate_public_http_url

_SENSITIVE_REDIRECT_HEADERS = frozenset(
    {"authorization", "cookie", "x-api-key", "proxy-authorization"}
)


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


@asynccontextmanager
async def request(method, url, *, timeout=10, **kwargs):
    connector = aiohttp.TCPConnector(resolver=PublicResolver(), use_dns_cache=False)
    req_kwargs = dict(kwargs)
    async with aiohttp.ClientSession(
        connector=connector,
        timeout=aiohttp.ClientTimeout(total=timeout),
        cookie_jar=aiohttp.DummyCookieJar(),
        auto_decompress=False,
    ) as session:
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
