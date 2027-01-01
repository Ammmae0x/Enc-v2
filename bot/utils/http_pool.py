"""Singleton pooled aiohttp.ClientSession for outbound HTTP (TurboViPlay, AniList, etc.)."""

from __future__ import annotations

import asyncio

import aiohttp

_DEFAULT_TIMEOUT = aiohttp.ClientTimeout(total=60, connect=15, sock_read=30)
_session: aiohttp.ClientSession | None = None
_session_loop: asyncio.AbstractEventLoop | None = None


async def get_http_session() -> aiohttp.ClientSession:
    """Return a shared, loop-bound pooled aiohttp.ClientSession (limit=16, DNS cache 300s, keepalive 60s)."""
    global _session, _session_loop
    loop = asyncio.get_running_loop()
    if _session is not None and not _session.closed and _session_loop is loop:
        return _session

    from .public_http import PublicResolver

    old_sess, old_loop = _session, _session_loop
    connector = aiohttp.TCPConnector(
        resolver=PublicResolver(),
        limit=16,
        ttl_dns_cache=300,
        keepalive_timeout=60,
    )
    new_sess = aiohttp.ClientSession(
        connector=connector,
        timeout=_DEFAULT_TIMEOUT,
        cookie_jar=aiohttp.DummyCookieJar(),
    )
    _session = new_sess
    _session_loop = loop
    if old_sess is not None and not old_sess.closed and old_loop is loop:
        try:
            await old_sess.close()
        except Exception:
            pass
    return new_sess


async def close_http_session() -> None:
    """Cleanly close the shared aiohttp.ClientSession on shutdown or loop teardown."""
    global _session, _session_loop
    sess = _session
    _session = None
    _session_loop = None
    if sess is not None and not sess.closed:
        try:
            await sess.close()
        except Exception:
            pass
