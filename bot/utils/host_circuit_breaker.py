"""Process-local admission and bounded failover for public media transfers."""

import asyncio
import email.utils
import math
import re
import ssl
import threading
import time
from collections import OrderedDict, deque
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC
from urllib.parse import urlsplit

from bot.utils.host_telemetry import normalize_host

DEFAULT_PROBE_TTL_S = 120.0
DEFAULT_MAX_CONCURRENCY = 4
DEFAULT_POST_429_PACE_S = 2.0
MAX_RETRY_AFTER_S = 3600.0
_RECOVERY_CLEAN_STREAK = 3
_ERROR_REASONS = frozenset({"429", "403", "401", "5xx", "tls", "stall", "network"})
_HTTP_STATUS_RE_MAP = (
    (re.compile(r"\b(?:http|status|error)\s*(?:code\s*)?401\b"), "401"),
    (re.compile(r"\b(?:http|status|error)\s*(?:code\s*)?403\b"), "403"),
    (re.compile(r"\b(?:http|status|error)\s*(?:code\s*)?429\b"), "429"),
    (re.compile(r"\b(?:http|status|error)\s*(?:code\s*)?5\d\d\b"), "5xx"),
)
_URL_STRIP_RE = re.compile(r"https?://\S+")


def parse_retry_after(headers, *, now_wall=None) -> float:
    """Parse HTTP Retry-After (delta-seconds or HTTP-date) case-insensitively, clamped to [0, MAX_RETRY_AFTER_S]."""
    if not headers:
        return 0.0
    raw = None
    if hasattr(headers, "get"):
        raw = headers.get("Retry-After")
        if raw is None:
            raw = headers.get("retry-after")
    if raw is None and hasattr(headers, "items"):
        for k, v in headers.items():
            if str(k).lower() == "retry-after":
                raw = v
                break
    if raw is None:
        return 0.0
    text = str(raw).strip()
    if not text:
        return 0.0
    try:
        secs = float(text)
    except ValueError:
        try:
            dt = email.utils.parsedate_to_datetime(text)
        except (TypeError, ValueError, OverflowError):
            return 0.0
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        ref = time.time() if now_wall is None else float(now_wall)
        secs = dt.timestamp() - ref
    if not math.isfinite(secs) or secs <= 0.0:
        return 0.0
    return min(MAX_RETRY_AFTER_S, secs)


def _runtime_limit(key: str, fallback, cast):
    try:
        from bot.utils.intel_settings import get_runtime_media_setting

        val = get_runtime_media_setting(key, fallback)
        if isinstance(val, bool):
            return cast(fallback)
        parsed = cast(val)
        if isinstance(parsed, float) and not math.isfinite(parsed):
            return cast(fallback)
        return parsed
    except Exception:
        return cast(fallback)


@dataclass(slots=True)
class _Host:
    seen: float
    outcomes: deque = field(default_factory=lambda: deque(maxlen=20))
    until: float = 0.0
    trips: int = 0
    probing: bool = False
    probe_until: float = 0.0
    reason: str = ""
    foreground_in_flight: int = 0
    prefetch_in_flight: int = 0
    recovery_remaining: int = 0
    pace_interval_s: float = 0.0
    next_admit_at: float = 0.0
    max_concurrency_override: int | None = None


class HostCircuitBreaker:
    def __init__(
        self,
        clock=time.monotonic,
        *,
        probe_ttl_s: float | None = None,
        max_concurrency: int | None = None,
        post_429_pace_s: float | None = None,
    ):
        self.clock = clock
        self._probe_ttl_override = probe_ttl_s
        self._max_concurrency_override = max_concurrency
        self._post_429_pace_override = post_429_pace_s
        self.hosts: OrderedDict[str, _Host] = OrderedDict()
        self.lock = threading.Lock()

    def _probe_ttl_s(self) -> float:
        if self._probe_ttl_override is not None:
            return max(1.0, float(self._probe_ttl_override))
        return max(15.0, min(600.0, _runtime_limit("dl_probe_ttl_s", DEFAULT_PROBE_TTL_S, float)))

    def _max_concurrency(self) -> int:
        if self._max_concurrency_override is not None:
            return max(1, int(self._max_concurrency_override))
        return max(1, min(8, _runtime_limit("dl_per_host_concurrency", DEFAULT_MAX_CONCURRENCY, int)))

    def _post_429_pace_s(self) -> float:
        if self._post_429_pace_override is not None:
            return max(0.0, float(self._post_429_pace_override))
        return max(0.0, min(30.0, _runtime_limit("dl_post_429_pace_s", DEFAULT_POST_429_PACE_S, float)))

    @staticmethod
    def _expire_stale_probe(row: _Host, now: float) -> None:
        if row.probing and row.probe_until > 0.0 and now >= row.probe_until:
            row.probing = False
            row.probe_until = 0.0

    def _prune(self, now: float) -> None:
        for host, state in tuple(self.hosts.items()):
            self._expire_stale_probe(state, now)
            if (
                now - state.seen >= 1800
                and now >= state.until
                and not state.probing
                and state.foreground_in_flight == 0
                and state.prefetch_in_flight == 0
            ):
                del self.hosts[host]

    def _effective_cap(self, row: _Host | None) -> int:
        base = self._max_concurrency()
        if row is None or row.max_concurrency_override is None:
            return base
        return max(1, min(base, row.max_concurrency_override))

    def _can_admit_locked(self, row: _Host | None, now: float, *, prefetch: bool) -> bool:
        if row is None:
            return True
        self._expire_stale_probe(row, now)
        if row.probing or now < row.until:
            return False
        if prefetch and (
            row.trips
            or row.foreground_in_flight > 0
            or row.recovery_remaining > 0
            or now < row.next_admit_at
        ):
            return False
        if row.recovery_remaining > 0 and now < row.next_admit_at:
            return False
        total_in_flight = row.foreground_in_flight + row.prefetch_in_flight
        if total_in_flight >= self._effective_cap(row):
            return False
        return True

    def admit(self, host, *, prefetch: bool = False) -> bool:
        norm = normalize_host(host)
        with self.lock:
            now = self.clock()
            self._prune(now)
            row = self.hosts.get(norm)
            if not row:
                return True
            if not self._can_admit_locked(row, now, prefetch=prefetch):
                return False
            if row.trips:
                row.probing = True
                row.probe_until = now + self._probe_ttl_s()
            elif row.recovery_remaining > 0 and row.pace_interval_s > 0.0:
                row.next_admit_at = now + row.pace_interval_s
            row.seen = now
            self.hosts.move_to_end(norm)
            return True

    def acquire_slot(self, host, *, prefetch: bool = False) -> tuple[bool, bool]:
        """Atomically reserve one per-host concurrency slot (and optional half-open probe lease).

        Returns `(admitted, acquired_probe)`. Callers MUST invoke `release_slot` when `admitted` is True.
        """
        norm = normalize_host(host)
        with self.lock:
            now = self.clock()
            self._prune(now)
            row = self.hosts.get(norm)
            if not self._can_admit_locked(row, now, prefetch=prefetch):
                return False, False
            if row is None:
                row = _Host(now)
                self.hosts[norm] = row
                if len(self.hosts) > 256:
                    self._evict_oldest_idle_locked()
            acquired_probe = False
            if row.trips:
                row.probing = True
                row.probe_until = now + self._probe_ttl_s()
                acquired_probe = True
            elif row.recovery_remaining > 0 and row.pace_interval_s > 0.0:
                row.next_admit_at = now + row.pace_interval_s
            if prefetch:
                row.prefetch_in_flight += 1
            else:
                row.foreground_in_flight += 1
            row.seen = now
            self.hosts.move_to_end(norm)
            return True, acquired_probe

    def release_slot(self, host, *, prefetch: bool = False, release_probe: bool = False) -> None:
        norm = normalize_host(host)
        with self.lock:
            row = self.hosts.get(norm)
            if not row:
                return
            if prefetch:
                if row.prefetch_in_flight > 0:
                    row.prefetch_in_flight -= 1
            elif row.foreground_in_flight > 0:
                row.foreground_in_flight -= 1
            if release_probe and row.probing:
                row.probing = False
                row.probe_until = 0.0
            row.seen = self.clock()

    @contextmanager
    def slot(self, host, *, prefetch: bool = False):
        """Context manager guaranteeing per-host slot & probe lease release on exception or cancel."""
        admitted, acquired_probe = self.acquire_slot(host, prefetch=prefetch)
        try:
            yield admitted
        finally:
            if admitted:
                self.release_slot(host, prefetch=prefetch, release_probe=acquired_probe)

    def _evict_oldest_idle_locked(self) -> None:
        for candidate, state in tuple(self.hosts.items()):
            if len(self.hosts) <= 256:
                break
            if (
                state.foreground_in_flight == 0
                and state.prefetch_in_flight == 0
                and not state.probing
            ):
                self.hosts.pop(candidate, None)
        # Only fall back to evicting non-in-flight entries; never drop active slots unless all entries are pinned.
        if len(self.hosts) > 256:
            for candidate, state in tuple(self.hosts.items()):
                if len(self.hosts) <= 256:
                    break
                if state.foreground_in_flight == 0 and state.prefetch_in_flight == 0:
                    self.hosts.pop(candidate, None)

    def record(self, host, reason="", retry_after=0):
        norm = normalize_host(host)
        try:
            ra_s = float(retry_after or 0.0)
        except (TypeError, ValueError, OverflowError):
            ra_s = 0.0
        if not math.isfinite(ra_s) or ra_s < 0.0:
            ra_s = 0.0
        ra_s = min(MAX_RETRY_AFTER_S, ra_s)
        with self.lock:
            now = self.clock()
            self._prune(now)
            row = self.hosts.setdefault(norm, _Host(now))
            self.hosts.move_to_end(norm)
            if len(self.hosts) > 256:
                self._evict_oldest_idle_locked()
            row.seen = now
            if reason is None:
                row.probing = False
                row.probe_until = 0.0
                return
            if not reason and row.probing:
                pace = self._post_429_pace_s()
                if pace > 0.0 or row.foreground_in_flight > 0 or row.prefetch_in_flight > 0:
                    row.probing = False
                    row.probe_until = 0.0
                    row.trips = 0
                    row.until = 0.0
                    row.outcomes.clear()
                    if pace > 0.0:
                        row.recovery_remaining = _RECOVERY_CLEAN_STREAK
                        row.pace_interval_s = pace
                        row.max_concurrency_override = 1
                        row.next_admit_at = 0.0
                    else:
                        row.reason = ""
                else:
                    del self.hosts[norm]
                return
            row.outcomes.append(bool(reason))
            if not reason:
                if row.trips > 0 and now >= row.until and not row.probing:
                    row.trips = 0
                    row.until = 0.0
                    row.reason = ""
                    row.outcomes.clear()
                if row.recovery_remaining > 0:
                    row.recovery_remaining -= 1
                    if row.recovery_remaining <= 0:
                        row.pace_interval_s = 0.0
                        row.max_concurrency_override = None
                        row.next_admit_at = 0.0
                        row.reason = ""
                    else:
                        row.pace_interval_s = round(row.pace_interval_s * 0.5, 3)
                        cur_cap = row.max_concurrency_override or 1
                        row.max_concurrency_override = min(self._max_concurrency(), cur_cap * 2)
                return
            row.reason = reason if reason in _ERROR_REASONS else "network"
            n = len(row.outcomes)
            failed = sum(row.outcomes)
            if (
                row.probing
                or ra_s > 0.0
                or (n >= 3 and all(list(row.outcomes)[-3:]))
                or (n >= 6 and failed * 2 >= n)
            ):
                prev_trips = row.trips
                row.trips = min(5, row.trips + 1)
                row.probing = False
                row.probe_until = 0.0
                row.recovery_remaining = 0
                row.pace_interval_s = 0.0
                row.next_admit_at = 0.0
                row.max_concurrency_override = None
                if ra_s > 0.0 and prev_trips == 0 and reason in ("429", "5xx"):
                    # Honor a server's explicit short Retry-After on the first trip instead of forcing 60s.
                    cooldown_s = max(1.0, ra_s)
                else:
                    backoff_s = min(600.0, float(60 * 2 ** (row.trips - 1)))
                    cooldown_s = max(ra_s, backoff_s)
                row.until = max(row.until, now + cooldown_s)

    def cooldown(self, host) -> float:
        """Remaining open-circuit time without consuming a half-open probe."""
        with self.lock:
            now = self.clock()
            row = self.hosts.get(normalize_host(host))
            if not row:
                return 0.0
            self._expire_stale_probe(row, now)
            return max(0.0, row.until - now)

    def host_reason(self, host) -> str:
        """Last failure reason for `host` without materializing a full snapshot."""
        with self.lock:
            now = self.clock()
            row = self.hosts.get(normalize_host(host))
            if not row:
                return ""
            self._expire_stale_probe(row, now)
            return row.reason

    def is_open(self, host) -> bool:
        """Side-effect-free check whether `host` is currently open-circuit or probing."""
        with self.lock:
            now = self.clock()
            row = self.hosts.get(normalize_host(host))
            if not row:
                return False
            self._expire_stale_probe(row, now)
            return row.probing or now < row.until

    def range_concurrency_cap(self, host) -> int | None:
        """Return an adaptive ranged-connection cap only while a host is probing or recovering."""
        with self.lock:
            now = self.clock()
            row = self.hosts.get(normalize_host(host))
            if not row:
                return None
            self._expire_stale_probe(row, now)
            if row.probing:
                return 1
            if row.recovery_remaining > 0 and row.max_concurrency_override is not None:
                return max(1, min(self._max_concurrency(), row.max_concurrency_override))
            return None

    def effective_concurrency(self, host) -> int:
        with self.lock:
            now = self.clock()
            row = self.hosts.get(normalize_host(host))
            if row:
                self._expire_stale_probe(row, now)
            return self._effective_cap(row)

    def pacing_delay(self, host) -> float:
        with self.lock:
            now = self.clock()
            row = self.hosts.get(normalize_host(host))
            if not row:
                return 0.0
            self._expire_stale_probe(row, now)
            if row.until > now:
                return row.until - now
            if row.recovery_remaining > 0 and row.next_admit_at > now:
                return row.next_admit_at - now
            return 0.0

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
            out = []
            for host, row in reversed(self.hosts.items()):
                if not (
                    row.trips
                    or row.recovery_remaining
                    or (row.outcomes and row.outcomes[-1])
                    or row.foreground_in_flight
                    or row.prefetch_in_flight
                ):
                    continue
                if row.until > now:
                    state = "OPEN"
                elif row.trips:
                    state = "HALF_OPEN"
                elif row.recovery_remaining > 0:
                    state = "RECOVERING"
                elif row.outcomes and row.outcomes[-1]:
                    state = "DEGRADED"
                else:
                    state = "CLOSED"
                out.append(
                    dict(
                        host=host,
                        state=state,
                        cooldown_s=max(0, math.ceil(row.until - now)),
                        reason=row.reason,
                        failures=sum(row.outcomes),
                        attempts=len(row.outcomes),
                        in_flight=row.foreground_in_flight + row.prefetch_in_flight,
                        foreground_in_flight=row.foreground_in_flight,
                        prefetch_in_flight=row.prefetch_in_flight,
                        max_concurrency=self._effective_cap(row),
                        pacing_interval_s=round(row.pace_interval_s, 3),
                        probe_active=bool(row.probing),
                    )
                )
            return out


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


# A source-specific refusal must still fail the job, but is not evidence
# that other media on the same origin is unavailable. Generic 403s and
# explicit anti-bot challenges remain circuit failures.
_ITEM_SPECIFIC_403_MARKERS = (
    "signature expired", "expired signature", "signature has expired",
    "token expired", "expired token", "token has expired", "token is expired",
    "url expired", "url has expired", "link expired", "link has expired",
    "request has expired", "nosuchkey", "does not exist",
    "private video", "content is private", "video is private", "file is private",
    "password-protected", "password required", "members only", "members-only",
)
_CHALLENGE_MARKERS = (
    "challenge", "captcha", "turnstile", "ddos-guard", "cloudflare",
    "bunnyshield", "shield-challenge", "verify you are human",
    "not a bot",
)


def _is_item_specific_403(message):
    return (not any(marker in message for marker in _CHALLENGE_MARKERS)
            and any(marker in message for marker in _ITEM_SPECIFIC_403_MARKERS))


def _failure(exc):
    raw_msg = str(exc).lower()
    message = _URL_STRIP_RE.sub(" ", raw_msg)
    status = getattr(exc, "status", None)
    if status == 401:
        return "401"
    if status == 403:
        return None if _is_item_specific_403(message) else "403"
    if status == 429:
        return "429"
    if isinstance(status, int) and 500 <= status < 600:
        return "5xx"
    if isinstance(status, int) and status in (400, 404, 410, 416, 451):
        return None
    if status is None and _HTTP_STATUS_RE_MAP[1][0].search(message):
        # Some public extractors provide only textual HTTP errors.
        if _is_item_specific_403(message):
            return None
    if any(x in message for x in _CHALLENGE_MARKERS) or "forbidden" in message:
        return "403"
    if any(
        x in message
        for x in (
            "paywall",
            "login required",
            "sign in",
            "log in to",
            "drm",
            "private video",
            "content is private",
            "password-protected",
            "password required",
            "members only",
            "members-only",
        )
    ):
        # Per-item access restrictions must not open the circuit breaker for the entire public host.
        return None
    if "unauthorized" in message:
        return "401"
    for pattern, code in _HTTP_STATUS_RE_MAP:
        if pattern.search(message):
            return code
    if "rate-limited" in message or "rate limit" in message or "too many requests" in message:
        return "429"
    if isinstance(exc, ssl.SSLError) or "certificate" in message or re.search(r"\b(?:tls|ssl)\b", message):
        return "tls"
    if isinstance(exc, TimeoutError) or "stalled" in message or "timed out" in message:
        return "stall"
    return "network" if isinstance(exc, ConnectionError) else None


class HostCoolingDownError(TimeoutError):
    """No eligible host was admitted; no media operation was attempted."""


async def with_mirrors(url, operation, *, registry=breaker, prefetch: bool = False):
    from bot.web.intake import resolve_and_validate_public_http_url

    attempts = 0
    failure = None
    has_slots = callable(getattr(registry, "acquire_slot", None)) and callable(
        getattr(registry, "release_slot", None)
    )
    has_reason = callable(getattr(registry, "host_reason", None))
    has_is_open = callable(getattr(registry, "is_open", None))
    for candidate in (url, *mirrors(url)):
        if attempts >= 3:
            break
        host = normalize_host(candidate)
        acquired_probe = False
        if has_slots:
            admitted, acquired_probe = registry.acquire_slot(host, prefetch=prefetch)
        else:
            admitted = registry.admit(host)
        if not admitted:
            if candidate == url:
                reason_now = (
                    registry.host_reason(host)
                    if has_reason
                    else next((h["reason"] for h in registry.snapshot() if h["host"] == host), "")
                )
                if reason_now in ("401", "403"):
                    break
            continue
        attempts += 1
        recorded = False
        try:
            if candidate != url:
                candidate = await resolve_and_validate_public_http_url(
                    candidate, fail_closed_on_dns_error=True
                )
            result = await operation(candidate)
        except asyncio.CancelledError:
            recorded = True
            if acquired_probe or not has_slots:
                registry.record(host, None)
            raise
        except Exception as exc:
            recorded = True
            reason = _failure(exc)
            resp_obj = getattr(exc, "response", None)
            exc_headers = getattr(exc, "headers", None) or getattr(resp_obj, "headers", None)
            delay = parse_retry_after(exc_headers)
            registry.record(host, reason, delay)
            still_closed = (not registry.is_open(host)) if has_is_open else registry.admit(host)
            if reason in (None, "401", "403") or still_closed:
                raise
            failure = exc
        else:
            recorded = True
            registry.record(host)
            return result
        finally:
            if has_slots:
                registry.release_slot(
                    host,
                    prefetch=prefetch,
                    release_probe=acquired_probe and not recorded,
                )
    if failure:
        raise failure
    raise HostCoolingDownError("Media host cooling down")
