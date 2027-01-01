"""Pure-stdlib thread-safe bounded per-host download speed and health telemetry."""

from __future__ import annotations

import math
import threading
import time
from collections import Counter, deque
from typing import Any
from urllib.parse import urlsplit

MAX_EVENTS = 200

_lock = threading.Lock()
_events: deque[tuple[float, str, bool, float, float, str, str]] = deque(maxlen=MAX_EVENTS)


def normalize_host(raw: str) -> str:
    """Return a clean lowercase hostname without scheme, credentials, path, query, or port."""
    text = str(raw or "").strip()
    if not text:
        return "unknown"
    candidate = text
    if "://" in text:
        try:
            parsed = urlsplit(text)
            candidate = parsed.hostname or ""
        except ValueError:
            candidate = ""
    else:
        # Strip any accidental path/query/fragment/userinfo/port.
        if "@" in candidate:
            candidate = candidate.rsplit("@", 1)[-1]
        for sep in ("/", "?", "#"):
            if sep in candidate:
                candidate = candidate.split(sep, 1)[0]
        if candidate.startswith("[") and "]" in candidate:
            candidate = candidate[1 : candidate.index("]")]
        elif candidate.count(":") == 1:
            candidate = candidate.split(":", 1)[0]
    host = candidate.strip().lower().rstrip(".")
    if not host or any(ch.isspace() or ord(ch) < 32 for ch in host):
        return "unknown"
    return host[:128]


def _clean_nonneg_float(value: Any) -> float:
    if isinstance(value, bool) or value is None:
        return 0.0
    try:
        num = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    if not math.isfinite(num) or num <= 0.0:
        return 0.0
    return num


def _clean_token(value: Any, *, max_len: int, lower: bool = False) -> str:
    text = str(value or "").strip()
    if lower:
        text = text.lower()
    # Keep short safe labels only (never raw URLs, headers, or query strings).
    if "://" in text or "?" in text or "&" in text or "@" in text:
        return ""
    cleaned = "_".join(text.split()) if lower else " ".join(text.split())
    return cleaned[:max_len]


def record_download_event(
    host: str,
    *,
    ok: bool,
    speed_mbs: float = 0.0,
    size_mb: float = 0.0,
    mode: str = "",
    error_category: str = "",
) -> None:
    """Record one bounded download outcome without storing URLs, tokens, or secrets."""
    norm_host = normalize_host(host)
    eff_ok = bool(ok)
    eff_speed = _clean_nonneg_float(speed_mbs) if eff_ok else 0.0
    eff_size = _clean_nonneg_float(size_mb) if eff_ok else 0.0
    eff_mode = _clean_token(mode, max_len=32, lower=False)
    eff_err = "" if eff_ok else _clean_token(error_category, max_len=48, lower=True)
    ts = time.time()
    with _lock:
        _events.append((ts, norm_host, eff_ok, eff_speed, eff_size, eff_mode, eff_err))


def clear_host_telemetry() -> None:
    """Clear all in-memory host telemetry events (used by tests and diagnostics)."""
    with _lock:
        _events.clear()


def get_host_health_snapshot() -> dict[str, Any]:
    """Aggregate per-host reliability and throughput metrics ordered by attempts descending."""
    with _lock:
        snapshot = list(_events)

    buckets: dict[str, dict[str, Any]] = {}
    for ts, host, ok, speed_mbs, _size_mb, mode, err_cat in snapshot:
        row = buckets.get(host)
        if row is None:
            row = {
                "host": host,
                "attempts": 0,
                "success_count": 0,
                "speed_sum": 0.0,
                "speed_count": 0,
                "max_speed_mbs": 0.0,
                "last_mode": "",
                "errors": Counter(),
                "last_seen_ts": 0.0,
            }
            buckets[host] = row
        row["attempts"] += 1
        if ok:
            row["success_count"] += 1
            if speed_mbs > 0.0:
                row["speed_sum"] += speed_mbs
                row["speed_count"] += 1
                if speed_mbs > row["max_speed_mbs"]:
                    row["max_speed_mbs"] = speed_mbs
        elif err_cat:
            row["errors"][err_cat] += 1
        if ts >= row["last_seen_ts"]:
            row["last_seen_ts"] = ts
            if mode:
                row["last_mode"] = mode

    hosts: list[dict[str, Any]] = []
    for row in buckets.values():
        attempts = row["attempts"]
        success_count = row["success_count"]
        speed_count = row["speed_count"]
        error_counts: dict[str, int] = {}
        top_err = ""
        if row["errors"]:
            ordered_errs = sorted(row["errors"].items(), key=lambda kv: (-kv[1], kv[0]))
            top_err = ordered_errs[0][0]
            error_counts = dict(ordered_errs[:5])
        hosts.append(
            {
                "host": row["host"],
                "attempts": attempts,
                "success_count": success_count,
                "success_rate_pct": round((success_count * 100.0) / attempts, 1) if attempts else 0.0,
                "avg_speed_mbs": round(row["speed_sum"] / speed_count, 2) if speed_count else 0.0,
                "max_speed_mbs": round(row["max_speed_mbs"], 2),
                "last_mode": row["last_mode"],
                "top_error_category": top_err,
                "error_counts": error_counts,
                "last_seen_ts": round(row["last_seen_ts"], 1),
            }
        )

    from bot.utils.host_circuit_breaker import breaker

    circuits = breaker.snapshot()
    hosts.sort(key=lambda item: (-item["attempts"], item["host"]))
    return {
        "circuits": circuits,
        "max_events": MAX_EVENTS,
        "event_count": len(snapshot),
        "summary": {
            "total_hosts": len(hosts),
            "open_circuits": sum(1 for c in circuits if c.get("state") == "OPEN"),
            "half_open_circuits": sum(1 for c in circuits if c.get("state") == "HALF_OPEN"),
            "recovering_circuits": sum(1 for c in circuits if c.get("state") == "RECOVERING"),
            "active_transfers": sum(int(c.get("in_flight") or 0) for c in circuits),
        },
        "hosts": hosts,
    }
