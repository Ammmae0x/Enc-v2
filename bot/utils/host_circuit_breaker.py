"""Process-local admission and bounded failover for public media transfers."""

import asyncio
import math
import re
import ssl
import threading
import time
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from bot.utils.host_telemetry import normalize_host


@dataclass(slots=True)
class _Host:
    seen: float
    outcomes: deque = field(default_factory=lambda: deque(maxlen=20))
    until: float = 0
    trips: int = 0
    probing: bool = False
    reason: str = ""


class HostCircuitBreaker:
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.hosts = OrderedDict()
        self.lock = threading.Lock()

    def _prune(self, now):
        for host, state in tuple(self.hosts.items()):
            if now - state.seen >= 1800 and now >= state.until and not state.probing:
                del self.hosts[host]

    def admit(self, host):
        with self.lock:
            now = self.clock()
            self._prune(now)
            row = self.hosts.get(normalize_host(host))
            if not row:
                return True
            if row.probing or now < row.until:
                return False
            row.probing = bool(row.trips)
            row.seen = now
            self.hosts.move_to_end(normalize_host(host))
            return True

    def record(self, host, reason="", retry_after=0):
        host = normalize_host(host)
        with self.lock:
            now = self.clock()
            self._prune(now)
            row = self.hosts.setdefault(host, _Host(now))
            self.hosts.move_to_end(host)
            if len(self.hosts) > 256:
                self.hosts.popitem(last=False)
            row.seen = now
            if reason is None:
                row.probing = False
                return
            if not reason and row.probing:
                del self.hosts[host]
                return
            row.outcomes.append(bool(reason))
            if not reason:
                return
            row.reason = (
                reason
                if reason in ("429", "403", "5xx", "tls", "stall", "network")
                else "network"
            )
            n = len(row.outcomes)
            failed = sum(row.outcomes)
            if (
                row.probing
                or retry_after > 0
                or (n >= 3 and all(list(row.outcomes)[-3:]))
                or (n >= 6 and failed * 2 >= n)
            ):
                row.trips = min(5, row.trips + 1)
                row.probing = False
                row.until = max(
                    row.until,
                    now + max(retry_after, min(600, 60 * 2 ** (row.trips - 1))),
                )

    def cooldown(self, host):
        """Remaining open-circuit time without consuming a half-open probe."""
        with self.lock:
            row = self.hosts.get(normalize_host(host))
            return max(0, row.until - self.clock()) if row else 0

    def reset(self, host):
        from bot.utils.operations_audit import record

        with self.lock:
            changed = self.hosts.pop(normalize_host(host), None) is not None
        if changed:
            record("host_breaker_reset")
        return changed

    def snapshot(self):
        with self.lock:
            now = self.clock()
            self._prune(now)
            return [
                dict(
                    host=host,
                    state="OPEN"
                    if row.until > now
                    else "HALF_OPEN"
                    if row.trips
                    else "DEGRADED",
                    cooldown_s=max(0, math.ceil(row.until - now)),
                    reason=row.reason,
                    failures=sum(row.outcomes),
                    attempts=len(row.outcomes),
                )
                for host, row in reversed(self.hosts.items())
                if row.trips or (row.outcomes and row.outcomes[-1])
            ]


breaker = HostCircuitBreaker()


def mirrors(url):
    from bot.utils import media_registry as registry

    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower().removeprefix("www.")
    if (
        parsed.scheme not in ("http", "https")
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or parsed.port is not None
    ):
        return ()
    # The canonical dedup table also contains short links. Only these public
    # route families have interchangeable identifiers across mirrors.
    families = (
        (registry.BUNKR_DOMAINS, r"/[afv]/[a-zA-Z0-9_-]+/?"),
        (registry.PIXELDRAIN_DOMAINS, r"/(?:u|l|api/file)/[a-zA-Z0-9_-]+/?"),
        (registry.FILESTER_DOMAINS, r"/(?:f|v)/[a-zA-Z0-9_-]+/?"),
    )
    for domains, pattern in families:
        if host in domains and re.fullmatch(pattern, parsed.path):
            canonical = registry._MIRROR_MAP.get(host, host)
            return tuple(
                "https://" + other + parsed.path
                for other in domains
                if other != host
                and (
                    domains is registry.BUNKR_DOMAINS
                    or registry._MIRROR_MAP.get(other, other) == canonical
                )
            )
    return ()


def _failure(exc):
    message = str(exc).lower()
    if any(
        x in message
        for x in (
            "challenge",
            "captcha",
            "shield",
            "turnstile",
            "ddos-guard",
            "cloudflare",
            "paywall",
            "login",
            "sign in",
            "drm",
            "private",
            "forbidden",
        )
    ):
        return "403"
    status = getattr(exc, "status", None)
    if status == 403 or "403" in message:
        return "403"
    if status == 429 or "rate-limited" in message or "429" in message:
        return "429"
    if (
        isinstance(status, int)
        and 500 <= status < 600
        or re.search(r"\b(?:http|status) 5\d\d\b", message)
    ):
        return "5xx"
    if isinstance(exc, ssl.SSLError) or "certificate" in message or "tls" in message:
        return "tls"
    if isinstance(exc, TimeoutError) or "stalled" in message or "timed out" in message:
        return "stall"
    return "network" if isinstance(exc, ConnectionError) else None


class HostCoolingDownError(TimeoutError):
    """No eligible host was admitted; no media operation was attempted."""


async def with_mirrors(url, operation, *, registry=breaker):
    from bot.web.intake import resolve_and_validate_public_http_url

    attempts = 0
    failure = None
    for candidate in (url, *mirrors(url)):
        if attempts >= 3:
            break
        host = normalize_host(candidate)
        if not registry.admit(host):
            if candidate == url and any(
                h["host"] == host and h["reason"] == "403" for h in registry.snapshot()
            ):
                break
            continue
        attempts += 1
        try:
            if candidate != url:
                candidate = await resolve_and_validate_public_http_url(
                    candidate, fail_closed_on_dns_error=True
                )
            result = await operation(candidate)
        except asyncio.CancelledError:
            registry.record(host, None)
            raise
        except Exception as exc:
            reason = _failure(exc)
            raw = (getattr(exc, "headers", None) or {}).get("Retry-After", "")
            delay = int(raw) if re.fullmatch(r"[0-9]{1,9}", str(raw)) else 0
            registry.record(host, reason, delay)
            if reason in (None, "403") or registry.admit(host):
                raise
            failure = exc
        else:
            registry.record(host)
            return result
    if failure:
        raise failure
    raise HostCoolingDownError("Media host cooling down")
