"""Pure-stdlib thread-safe bounded per-host download speed and health telemetry."""

from __future__ import annotations

import math
import re
import threading
import time
from collections import Counter, deque
from typing import Any
from urllib.parse import urlsplit

MAX_EVENTS = 200
_ALLOWED_STAGES = frozenset(
    {
        "",
        "preflight",
        "resolve",
        "backoff",
        "download",
        "merge",
        "verify",
        "complete",
        "cooldown_defer",
    }
)
_ALLOWED_SESSION_STATES = frozenset(
    {
        "",
        "public",
        "anonymous",
        "authorized",
        "expired",
        "revoked",
        "auth_required",
    }
)
_SAFE_LABEL_RE = re.compile(r"[^a-z0-9:._-]+")

_lock = threading.Lock()
_events: deque[
    tuple[float, str, bool, float, float, str, str, str, int | None, str, float, str, str, str, str]
] = deque(maxlen=MAX_EVENTS)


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


def _clean_nonneg_float(value: Any, *, max_val: float | None = None) -> float:
    if isinstance(value, bool) or value is None:
        return 0.0
    try:
        num = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    if not math.isfinite(num) or num <= 0.0:
        return 0.0
    if max_val is not None and num > max_val:
        return max_val
    return num


def _clean_token(value: Any, *, max_len: int, lower: bool = False) -> str:
    text = str(value or "").strip()
    if lower:
        text = text.lower()
    # Keep short safe labels only (never raw URLs, headers, or query strings).
    if "://" in text or "?" in text or "&" in text or "@" in text or "=" in text or ";" in text:
        return ""
    cleaned = "_".join(text.split()) if lower else " ".join(text.split())
    return cleaned[:max_len]


def _clean_enum_label(value: Any, *, max_len: int = 48) -> str:
    text = str(value or "").strip().lower()
    if not text or "://" in text or "?" in text or "&" in text or "@" in text or "/" in text or "=" in text:
        return ""
    cleaned = _SAFE_LABEL_RE.sub("_", text).strip("_")
    return cleaned[:max_len]


def _clean_http_status(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int) and 100 <= value <= 599:
        return value
    return None


def record_download_event(
    host: str,
    *,
    ok: bool,
    speed_mbs: float = 0.0,
    size_mb: float = 0.0,
    mode: str = "",
    error_category: str = "",
    extractor: str = "",
    http_status: int | None = None,
    stage: str = "",
    duration_ms: float = 0.0,
    retry_reason: str = "",
    session_state: str = "",
    evidence_code: str = "",
    retry_decision: str = "",
) -> None:
    """Record one bounded download outcome without storing URLs, tokens, or secrets."""
    norm_host = normalize_host(host)
    eff_ok = bool(ok)
    eff_speed = _clean_nonneg_float(speed_mbs) if eff_ok else 0.0
    eff_size = _clean_nonneg_float(size_mb) if eff_ok else 0.0
    eff_mode = _clean_token(mode, max_len=32, lower=False)
    eff_err = "" if eff_ok else _clean_token(error_category, max_len=48, lower=True)
    eff_extractor = _clean_enum_label(extractor, max_len=48)
    eff_status = _clean_http_status(http_status)
    raw_stage = str(stage or "").strip().lower()
    eff_stage = raw_stage if raw_stage in _ALLOWED_STAGES else ""
    eff_duration_ms = round(_clean_nonneg_float(duration_ms, max_val=86_400_000.0), 1)
    eff_retry_reason = _clean_enum_label(retry_reason, max_len=48)
    raw_session = str(session_state or "").strip().lower()
    eff_session_state = raw_session if raw_session in _ALLOWED_SESSION_STATES else ""
    eff_evidence = "" if eff_ok else _clean_enum_label(evidence_code, max_len=48)
    eff_retry_decision = _clean_enum_label(retry_decision, max_len=48)
    ts = time.time()
    with _lock:
        _events.append(
            (
                ts,
                norm_host,
                eff_ok,
                eff_speed,
                eff_size,
                eff_mode,
                eff_err,
                eff_extractor,
                eff_status,
                eff_stage,
                eff_duration_ms,
                eff_retry_reason,
                eff_session_state,
                eff_evidence,
                eff_retry_decision,
            )
        )


def clear_host_telemetry() -> None:
    """Clear all in-memory host telemetry events (used by tests and diagnostics)."""
    with _lock:
        _events.clear()


def get_host_health_snapshot() -> dict[str, Any]:
    """Aggregate per-host reliability, stage latency, and throughput metrics ordered by attempts descending."""
    with _lock:
        snapshot = list(_events)

    buckets: dict[str, dict[str, Any]] = {}
    stage_stats: dict[str, dict[str, float]] = {}
    global_errors: Counter[str] = Counter()
    global_extractors: Counter[str] = Counter()
    global_statuses: Counter[str] = Counter()
    global_evidence: Counter[str] = Counter()
    global_retry_decisions: Counter[str] = Counter()

    for (
        ts,
        host,
        ok,
        speed_mbs,
        _size_mb,
        mode,
        err_cat,
        extractor,
        http_status,
        stage,
        duration_ms,
        _retry_reason,
        _session_state,
        evidence_code,
        retry_decision,
    ) in snapshot:
        if stage:
            st = stage_stats.get(stage)
            if st is None:
                st = {"count": 0, "dur_count": 0, "dur_sum": 0.0, "max_ms": 0.0}
                stage_stats[stage] = st
            st["count"] += 1
            if duration_ms > 0.0:
                st["dur_count"] += 1
                st["dur_sum"] += duration_ms
                if duration_ms > st["max_ms"]:
                    st["max_ms"] = duration_ms
        if extractor:
            global_extractors[extractor] += 1
        if http_status is not None:
            global_statuses[str(http_status)] += 1
        if evidence_code:
            global_evidence[evidence_code] += 1
        if retry_decision:
            global_retry_decisions[retry_decision] += 1

        row = buckets.get(host)
        if row is None:
            row = {
                "host": host,
                "attempts": 0,
                "success_count": 0,
                "deferred_count": 0,
                "speed_sum": 0.0,
                "speed_count": 0,
                "max_speed_mbs": 0.0,
                "last_mode": "",
                "errors": Counter(),
                "last_seen_ts": 0.0,
            }
            buckets[host] = row
        if stage in ("cooldown_defer", "backoff"):
            if stage == "cooldown_defer":
                row["deferred_count"] += 1
            if ts >= row["last_seen_ts"]:
                row["last_seen_ts"] = ts
            continue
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
            global_errors[err_cat] += 1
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
        host_entry: dict[str, Any] = {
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
        if row["deferred_count"]:
            host_entry["deferred_count"] = row["deferred_count"]
        hosts.append(host_entry)

    stage_summary = {
        name: {
            "count": int(st["count"]),
            "avg_ms": round(st["dur_sum"] / st["dur_count"], 1) if st["dur_count"] else 0.0,
            "max_ms": round(st["max_ms"], 1),
        }
        for name, st in sorted(stage_stats.items())
    }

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
        "stage_summary": stage_summary,
        "error_category_counts": dict(sorted(global_errors.items(), key=lambda kv: (-kv[1], kv[0]))[:10]),
        "evidence_code_counts": dict(sorted(global_evidence.items(), key=lambda kv: (-kv[1], kv[0]))[:10]),
        "retry_decision_counts": dict(sorted(global_retry_decisions.items(), key=lambda kv: (-kv[1], kv[0]))[:10]),
        "extractor_counts": dict(sorted(global_extractors.items(), key=lambda kv: (-kv[1], kv[0]))[:10]),
        "http_status_counts": dict(sorted(global_statuses.items(), key=lambda kv: (-kv[1], kv[0]))[:10]),
        "hosts": hosts,
    }
