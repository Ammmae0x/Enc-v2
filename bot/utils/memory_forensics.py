"""On-demand RAM forensics, OOM pre-mortem blackbox, and /health -mem renderer.

Zero idle overhead: `tracemalloc` is NEVER started at import or boot time.
"""

from __future__ import annotations

import math
import threading
import time
import tracemalloc
from collections import deque
from typing import Any

from bot.utils.bot_utils import get_readable_file_size
from bot.utils.ui_utils import expandable_quote, html_escape, ui_button

STORE_KEY = "memory_blackbox"
BLACKBOX_MAXLEN = 60
BLACKBOX_SAMPLE_INTERVAL_S = 5.0
BLACKBOX_PERSIST_COOLDOWN_S = 60.0
TRACEMALLOC_DEFAULT_TTL_S = 600.0

_tm_lock = threading.Lock()
_tm_baseline: tracemalloc.Snapshot | None = None
_tm_started_at: float | None = None
_tm_deadline_mono: float | None = None
_tm_timer: threading.Timer | None = None
_tm_nframe: int = 5

_bb_lock = threading.Lock()
_blackbox: deque[dict[str, Any]] = deque(maxlen=BLACKBOX_MAXLEN)
_last_sample_mono: float = 0.0
_last_persist_mono: float = 0.0
_persisting = False
_last_oom_kill: int | None = None
_persisted_snapshot: dict[str, Any] | None = None


def _cancel_tm_timer_locked() -> None:
    global _tm_timer
    if _tm_timer is not None:
        try:
            _tm_timer.cancel()
        except RuntimeError:
            pass
        _tm_timer = None


def _stop_tracemalloc_locked() -> bool:
    global _tm_baseline, _tm_started_at, _tm_deadline_mono
    _cancel_tm_timer_locked()
    was_running = tracemalloc.is_tracing()
    _tm_baseline = None
    _tm_started_at = None
    _tm_deadline_mono = None
    if was_running:
        tracemalloc.stop()
    return was_running


def _auto_stop_tracemalloc() -> None:
    with _tm_lock:
        if _tm_deadline_mono is not None and time.monotonic() >= _tm_deadline_mono:
            _stop_tracemalloc_locked()


def start_tracemalloc(*, nframe: int = 5, ttl_s: float = TRACEMALLOC_DEFAULT_TTL_S) -> dict[str, Any]:
    """Start on-demand `tracemalloc` with a strict auto-stop TTL (default 10 minutes)."""
    global _tm_baseline, _tm_started_at, _tm_deadline_mono, _tm_timer, _tm_nframe
    frames = max(1, min(16, int(nframe or 5)))
    ttl = max(1.0, min(TRACEMALLOC_DEFAULT_TTL_S, float(ttl_s or TRACEMALLOC_DEFAULT_TTL_S)))
    with _tm_lock:
        _cancel_tm_timer_locked()
        if tracemalloc.is_tracing():
            tracemalloc.stop()
        try:
            tracemalloc.start(frames)
            _tm_nframe = frames
            _tm_baseline = tracemalloc.take_snapshot()
            _tm_started_at = time.time()
            _tm_deadline_mono = time.monotonic() + ttl
            timer = threading.Timer(ttl, _auto_stop_tracemalloc)
            timer.daemon = True
            _tm_timer = timer
            timer.start()
        except BaseException:
            # Snapshot allocation or timer startup can fail under memory
            # pressure. Don't leave tracing enabled without a working TTL.
            _stop_tracemalloc_locked()
            raise
        return {
            "ok": True,
            "tracing": True,
            "nframe": frames,
            "ttl_s": round(ttl, 1),
            "started_at": _tm_started_at,
        }


def snapshot_tracemalloc(*, top: int = 20) -> dict[str, Any]:
    """Return top-N `lineno` allocation diffs against the active baseline snapshot."""
    limit = max(1, min(50, int(top or 20)))
    with _tm_lock:
        if _tm_deadline_mono is not None and time.monotonic() >= _tm_deadline_mono:
            _stop_tracemalloc_locked()
            return {"ok": False, "tracing": False, "error": "tracemalloc session expired", "diffs": []}
        if not tracemalloc.is_tracing() or _tm_baseline is None:
            return {"ok": False, "tracing": False, "error": "tracemalloc is not running", "diffs": []}
        current = tracemalloc.take_snapshot()
        baseline = _tm_baseline
        cur_bytes, peak_bytes = tracemalloc.get_traced_memory()
        stats = current.compare_to(baseline, "lineno")[:limit]
        remaining_s = max(0.0, (_tm_deadline_mono or 0.0) - time.monotonic())
    diffs = []
    for st in stats:
        frame = st.traceback[0] if st.traceback else None
        diffs.append(
            {
                "file": frame.filename if frame else "<unknown>",
                "line": frame.lineno if frame else 0,
                "size_diff_bytes": int(st.size_diff),
                "size_bytes": int(st.size),
                "count_diff": int(st.count_diff),
                "count": int(st.count),
            }
        )
    return {
        "ok": True,
        "tracing": True,
        "current_bytes": int(cur_bytes),
        "peak_bytes": int(peak_bytes),
        "remaining_s": round(remaining_s, 1),
        "diffs": diffs,
    }


def stop_tracemalloc() -> dict[str, Any]:
    """Stop on-demand `tracemalloc` and release its baseline snapshot."""
    with _tm_lock:
        stopped = _stop_tracemalloc_locked()
    return {"ok": True, "tracing": False, "was_running": stopped}


def tracemalloc_status() -> dict[str, Any]:
    with _tm_lock:
        if _tm_deadline_mono is not None and time.monotonic() >= _tm_deadline_mono:
            _stop_tracemalloc_locked()
        active = tracemalloc.is_tracing()
        cur_b, peak_b = tracemalloc.get_traced_memory() if active else (0, 0)
        rem_s = max(0.0, (_tm_deadline_mono or 0.0) - time.monotonic()) if active and _tm_deadline_mono else 0.0
        return {
            "tracing": active,
            "nframe": _tm_nframe if active else None,
            "started_at": _tm_started_at if active else None,
            "remaining_s": round(rem_s, 1) if active else 0.0,
            "current_bytes": int(cur_b),
            "peak_bytes": int(peak_b),
        }


def _persist_blackbox_snapshot(snapshot: dict[str, Any]) -> bool:
    """Persist the blackbox ring atomically to SQLite (and MongoDB mirror when enabled)."""
    try:
        from bot.utils import local_db_utils

        state, closed = local_db_utils._get_state_status()
        if state is None or closed:
            return False
        res = local_db_utils._commit(**{STORE_KEY: snapshot})
        return res is not False
    except (OSError, RuntimeError, ValueError, TypeError):
        return False


def get_persisted_blackbox() -> dict[str, Any] | None:
    """Load the latest persisted OOM pre-mortem blackbox snapshot."""
    with _bb_lock:
        if _persisted_snapshot is not None:
            return dict(_persisted_snapshot)
        if _persisting:
            # A local commit may still be awaiting its durable mirror.
            return None
        attempt = _last_persist_mono
    try:
        from bot.utils import local_db_utils

        state, closed = local_db_utils._get_state_status()
        if state is None or closed:
            return None
        data = state.read(STORE_KEY)
        with _bb_lock:
            if _persisted_snapshot is not None:
                return dict(_persisted_snapshot)
            # The DB read was concurrent with a write. Do not publish its
            # potentially rolled-back value if that write was unconfirmed.
            if _persisting or attempt != _last_persist_mono:
                return None
        if isinstance(data, dict) and data.get("samples"):
            return data
    except (OSError, RuntimeError, ValueError, TypeError):
        return None
    return None


def _valid_memory_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value < math.inf


def _measured_mib(value: Any) -> float | None:
    """Keep unavailable measurements distinct from genuinely empty counters."""
    return round(value / 1048576, 1) if _valid_memory_number(value) else None


def record_blackbox_sample(
    mem: dict[str, Any] | None = None,
    *,
    force: bool = False,
    min_interval_s: float = BLACKBOX_SAMPLE_INTERVAL_S,
    persist_cooldown_s: float = BLACKBOX_PERSIST_COOLDOWN_S,
    now_mono: float | None = None,
    active_stages: tuple[str, ...] = (),
    loop_lag_ms: float | None = None,
) -> dict[str, Any] | None:
    """Append a compact sample to the 60-slot ring and persist atomically on OOM danger."""
    global _last_sample_mono, _last_persist_mono, _last_oom_kill, _persisted_snapshot, _persisting
    if mem is None:
        from bot.utils.telemetry import read_container_memory

        mem = read_container_memory()
    now_m = time.monotonic() if now_mono is None else float(now_mono)
    with _bb_lock:
        if not force and _last_sample_mono > 0 and (now_m - _last_sample_mono) < min_interval_s:
            return None
        _last_sample_mono = now_m
        stat = mem.get("stat") if isinstance(mem.get("stat"), dict) else {}
        events = mem.get("events") if isinstance(mem.get("events"), dict) else {}
        psi = mem.get("psi") if isinstance(mem.get("psi"), dict) else {}
        psi_full = psi.get("full") if isinstance(psi.get("full"), dict) else {}
        pressure_pct = round(float(mem.get("pressure_pct", mem.get("pct", 0.0)) or 0.0), 1)
        psi_full_avg10 = float(psi_full.get("avg10", 0.0) or 0.0)
        oom_kill = int(events.get("oom_kill", 0) or 0)
        oom_kill_inc = _last_oom_kill is not None and oom_kill > _last_oom_kill
        _last_oom_kill = oom_kill

        from bot.utils.telemetry import read_process_counts

        child_count, fd_count = read_process_counts()
        headroom = mem.get("available_bytes") if mem.get("explicit_limit") else None
        sample = {
            "active_stages": list(active_stages),
            "event_loop_lag_ms": round(loop_lag_ms, 1) if loop_lag_ms is not None else None,
            "child_process_count": child_count,
            "cgroup_headroom_mb": round(headroom / 1048576, 1) if isinstance(headroom, (int, float)) else None,
            "open_fd_count": fd_count,
            "ts": round(time.time(), 1),
            "used_mb": round(float(mem.get("used_bytes", 0) or 0) / 1048576.0, 1),
            "anon_mb": round(float(stat.get("anon", 0) or 0) / 1048576.0, 1),
            "avail_mb": round(float(mem.get("available_bytes", mem.get("free_bytes", 0)) or 0) / 1048576.0, 1),
            "pct": pressure_pct,
            "psi_full10": round(psi_full_avg10, 2),
            "oom_kill": oom_kill,
        }
        # The working-set budget omits inactive file cache, whereas the
        # provider's raw memory metric may include it. Preserve both without
        # changing pressure admission, triggering additional durable writes,
        # or taking another cgroup sample. Missing counters stay unknown.
        if mem.get("explicit_limit") and mem.get("source") == "cgroup_v2":
            sample["raw_used_mb"] = _measured_mib(mem.get("raw_used_bytes"))
            sample["raw_limit_mb"] = _measured_mib(mem.get("limit_bytes"))
            if mem.get("stat_complete"):
                for key in ("file", "inactive_file", "shmem"):
                    sample[f"{key}_mb"] = _measured_mib(stat.get(key))
        _blackbox.append(sample)

        triggers: list[str] = []
        if pressure_pct >= 88.0:
            triggers.append(f"pressure_pct={pressure_pct}")
        if psi_full_avg10 >= 5.0:
            triggers.append(f"psi_full_avg10={psi_full_avg10}")
        if oom_kill_inc:
            triggers.append(f"oom_kill={oom_kill}")

        persisted = False
        snapshot: dict[str, Any] | None = None
        if (
            triggers and not _persisting
            and (_last_persist_mono <= 0 or (now_m - _last_persist_mono) >= persist_cooldown_s)
        ):
            _last_persist_mono = now_m
            snapshot = {
                "updated_at": round(time.time(), 1),
                "trigger": ",".join(triggers),
                "samples": list(_blackbox),
            }
            _persisting = True

    if snapshot is not None:
        # Storage may block or fail under memory/disk pressure. Keep readers
        # on the last confirmed snapshot and retain the attempt cooldown.
        try:
            persisted = _persist_blackbox_snapshot(snapshot)
        finally:
            with _bb_lock:
                if persisted:
                    _persisted_snapshot = snapshot
                _persisting = False
    return {**sample, "persisted": persisted, "triggers": triggers}


def collect_python_container_counts() -> dict[str, Any]:
    """Return bounded sizes of major in-memory Python containers (zero object graph walks)."""
    counts: dict[str, Any] = {}
    try:
        from bot.config import _bot

        counts["queue"] = len(getattr(_bot, "queue", None) or {})
        counts["queue_meta"] = len(getattr(_bot, "queue_meta", None) or {})
        counts["batch_queue"] = len(getattr(_bot, "batch_queue", None) or {})
        hist = getattr(_bot, "encode_history", None)
        counts["encode_history_records"] = len(hist.get("records") or []) if isinstance(hist, dict) else 0
    except (ImportError, AttributeError, TypeError):
        counts.setdefault("queue", 0)
    try:
        from bot.utils import log_utils

        counts["error_ring"] = len(log_utils._error_ring_buffer)
        counts["live_log_ring"] = len(log_utils._live_log_ring)
    except (ImportError, AttributeError, TypeError):
        counts.setdefault("error_ring", 0)
    try:
        from bot.utils import queue_query

        counts["qfilter_tokens"] = len(queue_query._QFILTER_TOKENS)
        counts["completed_qids"] = len(queue_query._COMPLETED_QIDS)
        counts["has_undo_snapshot"] = queue_query._UNDO_SNAPSHOT is not None
    except (ImportError, AttributeError, TypeError):
        counts.setdefault("qfilter_tokens", 0)
    try:
        from bot.web import media

        try:
            thumbs_vals = list(media.thumbs.values())
            counts["media_thumbs"] = len(thumbs_vals)
            counts["media_thumbs_bytes"] = sum(len(v[1]) for v in thumbs_vals)
        except RuntimeError:
            counts["media_thumbs"] = len(media.thumbs)
            counts["media_thumbs_bytes"] = 0
        counts["has_preview_cache"] = media.preview_cache is not None
        counts["has_live_comparison"] = media.live_comparison is not None
    except (ImportError, AttributeError, TypeError):
        counts.setdefault("media_thumbs", 0)
    try:
        from bot.utils import storyboard

        try:
            strips_vals = list(storyboard._strips.values())
            counts["storyboard_strips"] = len(strips_vals)
            counts["storyboard_bytes"] = sum(len(v[0]) for v in strips_vals)
        except RuntimeError:
            counts["storyboard_strips"] = len(storyboard._strips)
            counts["storyboard_bytes"] = 0
    except (ImportError, AttributeError, TypeError):
        counts.setdefault("storyboard_strips", 0)
    return counts


def collect_memory_diagnostics() -> dict[str, Any]:
    """Return full on-demand memory diagnostic payload for `/api/ops/memory` and `/health -mem`."""
    from bot.utils.telemetry import read_container_memory, read_process_tree_memory

    mem = read_container_memory()
    tree = read_process_tree_memory()
    with _bb_lock:
        bb_len = len(_blackbox)
    return {
        "cgroup": mem,
        "processes": tree,
        "containers": collect_python_container_counts(),
        "tracemalloc": tracemalloc_status(),
        "blackbox_samples_buffered": bb_len,
        "blackbox_persisted": get_persisted_blackbox(),
    }


def render_health_mem_card() -> tuple[str, list[list[Any]]]:
    """Build compact HTML `/health -mem` diagnostics card."""
    diag = collect_memory_diagnostics()
    mem = diag["cgroup"]
    stat = mem.get("stat") if isinstance(mem.get("stat"), dict) else {}
    events = mem.get("events") if isinstance(mem.get("events"), dict) else {}
    psi = mem.get("psi") if isinstance(mem.get("psi"), dict) else {}
    tree = diag["processes"]
    counts = diag["containers"]
    bb = diag.get("blackbox_persisted")
    tm = diag.get("tracemalloc") or {}

    def _mb(val: Any) -> str:
        return get_readable_file_size(int(val)) if isinstance(val, (int, float)) and val >= 0 else "n/a"

    lines = [
        "<b>🔬 Memory Forensics (<code>/health -mem</code>)</b>",
        "",
        (
            f"• <b>Source:</b> <code>{html_escape(str(mem.get('source', '?')))}</code> | "
            f"<b>Used:</b> <code>{_mb(mem.get('used_bytes', 0))} / {_mb(mem.get('limit_bytes', 0))}</code> "
            f"(<code>{mem.get('pressure_pct', mem.get('pct', 0.0))}%</code>)"
        ),
    ]
    if mem.get("peak_bytes") is not None:
        lines.append(
            f"• <b>Peak:</b> <code>{_mb(mem.get('peak_bytes'))}</code> | "
            f"<b>Swap:</b> <code>{_mb(mem.get('swap_bytes') or 0)}</code>"
        )
    if stat:
        lines.append(
            "<pre><code>"
            f"anon={_mb(stat.get('anon', 0))}  file={_mb(stat.get('file', 0))}\n"
            f"active={_mb(stat.get('active_file', 0))}  inactive={_mb(stat.get('inactive_file', 0))}\n"
            f"kstack={_mb(stat.get('kernel_stack', 0))}  slab={_mb(stat.get('slab_reclaimable', 0))}/{_mb(stat.get('slab_unreclaimable', 0))}\n"
            f"shmem={_mb(stat.get('shmem', 0))}"
            "</code></pre>"
        )
    if events:
        lines.append(
            f"• <b>Events:</b> <code>high={events.get('high', 0)} max={events.get('max', 0)} "
            f"oom={events.get('oom', 0)} oom_kill={events.get('oom_kill', 0)}</code>"
        )
    if psi:
        some = psi.get("some") or {}
        full = psi.get("full") or {}
        lines.append(
            f"• <b>PSI avg10/60/300:</b> "
            f"<code>some={some.get('avg10', 0)}/{some.get('avg60', 0)}/{some.get('avg300', 0)} "
            f"full={full.get('avg10', 0)}/{full.get('avg60', 0)}/{full.get('avg300', 0)}</code>"
        )
    main_p = tree.get("main") or {}
    proc_lines = [
        (
            f"main (pid {main_p.get('pid', '?')}): Rss={_mb(main_p.get('Rss', 0))} "
            f"Pss={_mb(main_p.get('Pss', 0))} Anon={_mb(main_p.get('Anonymous', 0))} "
            f"SwapPss={_mb(main_p.get('SwapPss', 0))}"
        )
    ]
    for child in (tree.get("children") or [])[:6]:
        proc_lines.append(
            f"{child.get('name', '?')} (pid {child.get('pid', '?')}): "
            f"Rss={_mb(child.get('Rss', 0))} Pss={_mb(child.get('Pss', 0))}"
        )
    lines.append(expandable_quote("\n".join(proc_lines)))

    cnt_summary = ", ".join(f"{k}={v}" for k, v in counts.items())
    lines.append(f"• <b>Containers:</b> <code>{html_escape(cnt_summary)}</code>")
    lines.append(
        f"• <b>tracemalloc:</b> <code>{'ON' if tm.get('tracing') else 'OFF (zero idle overhead)'}</code>"
    )
    if isinstance(bb, dict) and bb.get("samples"):
        samples = bb["samples"]
        peak_s = max(samples, key=lambda s: float(s.get("pct", 0.0) or 0.0))
        lines.append(
            f"• <b>Last OOM Blackbox:</b> <code>{html_escape(str(bb.get('trigger', '?')))}</code> "
            f"({len(samples)} samples, peak {peak_s.get('pct', '?')}% / anon {peak_s.get('anon_mb', '?')} MiB)"
        )
        # Use one actual sample at the raw peak. Mixing independent maxima
        # would invent a memory split that never existed.
        raw_samples = [row for row in samples if _valid_memory_number(row.get("raw_used_mb"))]
        if raw_samples:
            raw = max(raw_samples, key=lambda row: row["raw_used_mb"])

            def _label(key: str) -> str:
                value = raw.get(key)
                return f"{value:.1f}" if _valid_memory_number(value) else "n/a"

            lines.append(
                f"• <b>Raw peak:</b> <code>{_label('raw_used_mb')} / {_label('raw_limit_mb')} MiB</code> "
                f"(anon {_label('anon_mb')}, file {_label('file_mb')}, "
                f"inactive {_label('inactive_file_mb')}, shmem {_label('shmem_mb')} MiB)"
            )
    buttons = [[ui_button("🔄 Refresh Health", data="hlth_ref", style="primary")]]
    return "\n".join(lines), buttons
