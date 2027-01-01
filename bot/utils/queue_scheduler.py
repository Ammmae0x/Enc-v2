"""Shared queue eligibility, scheduling costs and safe operator filters."""

import math
import time
from functools import lru_cache
from urllib.parse import urlsplit


def number(raw):
    if raw is None or isinstance(raw, bool):
        return 0
    try:
        value = float(raw)
        return (
            value
            if value > 0 and math.isfinite(value)
            else 0
        )
    except (ValueError, TypeError, OverflowError):
        return 0


def mode(state):
    value = str(getattr(state, "queue_scheduler", "fifo")).lower()
    return value if value in ("sjf", "smart_hybrid") else "fifo"


def priority(meta):
    if not isinstance(meta, dict):
        return 1
    value = meta.get("priority", 1)
    if type(value) is int:
        return value
    if isinstance(value, bool):
        return 1
    try:
        return int(value)
    except (ValueError, TypeError, OverflowError):
        return 1


@lru_cache(maxsize=1024)
def _normalize_host(raw: str) -> str:
    try:
        parsed = urlsplit(raw)
        if parsed.scheme not in ("https", "http") or not parsed.hostname:
            return ""
        return (
            parsed.hostname.rstrip(".")
            .encode("idna")
            .decode("ascii")
            .lower()
            .removeprefix("www.")
        )
    except (ValueError, UnicodeError):
        return ""


@lru_cache(maxsize=1024)
def _normalize_authority(authority: str) -> str:
    host = authority.rstrip(".").lower()
    if not host:
        return ""
    if host.isascii() and all(ch.isalnum() or ch in "-." for ch in host):
        return host.removeprefix("www.")
    try:
        return host.encode("idna").decode("ascii").lower().removeprefix("www.")
    except UnicodeError:
        return ""


def job_host(entry, meta):
    try:
        raw = meta.get("yt_url") or entry[2][4][1]
        if not isinstance(raw, str) or len(raw) > 16384:
            return ""
        if raw.startswith("https://"):
            rest = raw[8:]
        elif raw.startswith("http://"):
            rest = raw[7:]
        else:
            return _normalize_host(raw)
        end = len(rest)
        for sep in ("/", "?", "#"):
            idx = rest.find(sep)
            if idx != -1 and idx < end:
                end = idx
        authority = rest[:end]
        if (
            not authority
            or any(ch in authority for ch in (":", "@", "[", "]", "%", "\\"))
            or not authority.isascii()
        ):
            return _normalize_host(raw)
        return _normalize_authority(authority)
    except (AttributeError, IndexError, KeyError, TypeError, ValueError, UnicodeError):
        return ""


def cost(meta):
    seconds = number(meta.get("media_seconds"))
    size = number(meta.get("size_bytes"))
    # A timing bucket needs duration or bytes to estimate work. Leave unknown
    # jobs at infinity without re-reading history for every incomplete row.
    if not seconds and not size:
        return math.inf

    from bot.utils.history_utils import bucket_seconds

    measured = bucket_seconds(
        seconds, size, meta.get("vcodec") or meta.get("codec"), meta.get("height"),
        preset=meta.get("preset"),
    )
    return measured or seconds or size / 1e6 or math.inf


def rank(row, policy, now, *, best_rank=None):
    # Once aged, even unknown sizes precede all unaged peers in this tier.
    age = (
        max(0, now - (number(row.get("enqueued_at")) or now))
        if policy == "smart_hybrid"
        else 0
    )
    if age >= 21600:
        return (0, -age)
    if row.get("queue_front"):
        return (1, 0)
    # Once an aged/front candidate exists in the same priority lane, a
    # cost-based rank cannot beat it, regardless of the EWMA estimate.
    if best_rank is not None and best_rank[0] < 2:
        return (2, math.inf)
    return (2, cost(row) / (1 + age / 1800))


def stamp_missing(queue, meta, now=None):
    """Called under queue_lock on first hybrid claim for legacy entries."""
    stamp = now if now is not None else time.time()
    for key in queue:
        old = meta.get(key, {})
        if isinstance(old, dict) and not number(old.get("enqueued_at")):
            meta[key] = dict(old, enqueued_at=stamp)
