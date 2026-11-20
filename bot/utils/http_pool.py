"""Singleton pooled aiohttp.ClientSession for outbound HTTP (TurboViPlay, AniList, etc.)."""

from __future__ import annotations

import asyncio
from typing import Optional

import aiohttp

_session: Optional[aiohttp.ClientSession] = None
_session_loop: Optional[asyncio.AbstractEventLoop] = None


async def get_http_session() -> aiohttp.ClientSession:
    """Return a shared, loop-bound pooled aiohttp.ClientSession (limit=16, DNS cache 300s, keepalive 60s)."""
    global _session, _session_loop
    loop = asyncio.get_running_loop()
    if _session is not None and not _session.closed and _session_loop is loop:
        return _session

    if _session is not None and not _session.closed:
        try:
            await _session.close()
        except Exception:
            pass

    connector = aiohttp.TCPConnector(
        limit=16,
        ttl_dns_cache=300,
        keepalive_timeout=60,
    )
    _session = aiohttp.ClientSession(connector=connector)
    _session_loop = loop
    return _session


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
