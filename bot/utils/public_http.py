"""Guard redirects and the addresses actually returned to the HTTP connector."""

import ipaddress
from contextlib import asynccontextmanager
from urllib.parse import urljoin

import aiohttp

from bot.web.intake import _is_forbidden_ip, resolve_and_validate_public_http_url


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
                method, url, allow_redirects=False, **kwargs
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
                url = next_url
        raise ValueError("Too many redirects")
