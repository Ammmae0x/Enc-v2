"""Container cgroup v1/v2 resource detection and live /health observability card."""

from __future__ import annotations

import ctypes
import gc
import math
import os
import shutil
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import psutil

from bot import botStartTime
from bot.config import _bot, conf
from bot.utils.bot_utils import get_readable_file_size, time_formatter
from bot.utils.ui_utils import (
    expandable_quote,
    html_escape,
    render_progress_bar,
    ui_button,
)

# Sentinel threshold above which cgroup memory limits represent "unlimited" (~1 PiB)
_UNLIMITED_MEM_THRESHOLD = 1 << 50
_cpu_sample_lock = threading.Lock()
_prev_cpu_samples: dict[tuple[str, str], tuple[int, float, float | None]] = {}
_mem_cache_lock = threading.Lock()
_mem_cache: dict[tuple[str, str, bool], tuple[float, dict[str, Any]]] = {}
_mem_ewma_pressure: dict[tuple[str, str, bool], float] = {}
_libc_lock = threading.Lock()
_libc_handle: Any = False

_CGROUP_V2_STAT_KEYS = (
    "anon",
    "file",
    "inactive_file",
    "active_file",
    "kernel_stack",
    "slab_reclaimable",
    "slab_unreclaimable",
    "shmem",
)


def _read_first_line(path: str) -> str | None:
    try:
        if not os.path.isfile(path):
            return None
        with open(path, "r", encoding="utf-8") as fh:
            return fh.readline().strip()
    except OSError:
        return None


def _read_cgroup_stat_value(path: str, key: str) -> int:
    try:
        if not os.path.isfile(path):
            return 0
        with open(path, "r", encoding="utf-8") as fh:
            for line in fh:
                parts = line.split()
                if len(parts) >= 2 and parts[0] == key:
                    return max(0, int(parts[1]))
    except (OSError, ValueError, TypeError):
        pass
    return 0


_DEFAULT_READ_CGROUP_STAT_VALUE = _read_cgroup_stat_value


def _read_cgroup_stat_map(path: str, keys: tuple[str, ...] = _CGROUP_V2_STAT_KEYS) -> dict[str, int]:
    """Parse multiple keys from a cgroup stat/events file in a single pass."""
    result = {k: 0 for k in keys}
    if _read_cgroup_stat_value is not _DEFAULT_READ_CGROUP_STAT_VALUE:
        for k in keys:
            result[k] = max(0, int(_read_cgroup_stat_value(path, k) or 0))
        return result
    wanted = set(keys)
    if keys == _CGROUP_V2_STAT_KEYS:
        result["_complete"] = 0
    try:
        if not os.path.isfile(path):
            return result
        with open(path, "r", encoding="utf-8") as fh:
            for line in fh:
                parts = line.split()
                if len(parts) >= 2 and parts[0] in wanted:
                    try:
                        result[parts[0]] = max(0, int(parts[1]))
                        wanted.discard(parts[0])
                        if keys == _CGROUP_V2_STAT_KEYS and not ({"anon", "file"} & wanted):
                            result["_complete"] = 1
                    except (ValueError, TypeError):
                        pass
    except OSError:
        pass
    return result


def _read_cgroup_pressure(path: str) -> dict[str, dict[str, float]] | None:
    """Parse Linux PSI `memory.pressure` (`some`/`full` `avg10/60/300`)."""
    try:
        if not os.path.isfile(path):
            return None
        out: dict[str, dict[str, float]] = {}
        with open(path, "r", encoding="utf-8") as fh:
            for line in fh:
                parts = line.strip().split()
                if not parts or parts[0] not in ("some", "full"):
                    continue
                bucket: dict[str, float] = {}
                for token in parts[1:]:
                    if "=" not in token:
                        continue
                    k, v = token.split("=", 1)
                    if k in ("avg10", "avg60", "avg300"):
                        try:
                            bucket[k] = round(max(0.0, float(v)), 2)
                        except ValueError:
                            pass
                if bucket:
                    out[parts[0]] = bucket
        return out or None
    except OSError:
        return None


def _read_optional_int(path: str) -> int | None:
    raw = _read_first_line(path)
    if raw is None or raw.lower() == "max":
        return None
    try:
        return max(0, int(raw))
    except (ValueError, TypeError):
        return None


_DEFAULT_READ_FIRST_LINE = _read_first_line


def _resolve_self_cgroup_dirs(default_v2: str, default_v1: str) -> tuple[str, str]:
    """Resolve the container's own cgroup v2/v1 directory from `/proc/self/cgroup` when available."""
    v2_dir = default_v2
    v1_dir = default_v1
    if default_v2 == "/sys/fs/cgroup" or default_v1 == "/sys/fs/cgroup/memory":
        try:
            if os.path.isfile("/proc/self/cgroup"):
                with open("/proc/self/cgroup", "r", encoding="utf-8") as fh:
                    for line in fh:
                        parts = line.strip().split(":", 2)
                        if len(parts) != 3:
                            continue
                        _hier, controllers, rel_path = parts
                        rel = rel_path.lstrip("/")
                        if not rel:
                            continue
                        if not controllers and default_v2 == "/sys/fs/cgroup":
                            cand = os.path.join("/sys/fs/cgroup", rel)
                            if os.path.isfile(os.path.join(cand, "memory.current")):
                                v2_dir = cand
                        elif "memory" in controllers.split(",") and default_v1 == "/sys/fs/cgroup/memory":
                            cand = os.path.join("/sys/fs/cgroup/memory", rel)
                            if os.path.isfile(os.path.join(cand, "memory.usage_in_bytes")):
                                v1_dir = cand
        except OSError:
            pass
    return v2_dir, v1_dir


_DEFAULT_RESOLVE_SELF_CGROUP_DIRS = _resolve_self_cgroup_dirs


def require_encode_probe_headroom(memory: dict[str, Any], minimum_mb: int = 128) -> None:
    """Refuse a disposable encoder when its known memory budget is tight.

    A small decoder/filter/encoder pipeline can need substantially more memory
    than a frame-only probe. Reserve at least 256 MiB on a one-GiB container.
    Unknown telemetry is not treated as a measured zero.
    """
    mib = 1024**2
    limit = memory.get("effective_limit_bytes") or memory.get("limit_bytes")
    available = memory.get("available_bytes")
    if available is None:
        available = memory.get("free_bytes")
    if type(available) not in (int, float) or not math.isfinite(available):
        return
    floor = minimum_mb * mib
    if type(limit) in (int, float) and 0 < limit <= 1024 * mib:
        floor = max(floor, 256 * mib)
    if available < floor:
        raise RuntimeError(
            f"Insufficient headroom for temporary encode probe "
            f"({max(0, available) / mib:.0f} MiB available; {floor / mib:.0f} MiB required)"
        )


def _attach_smoothed_pressure(key: tuple[str, str, bool], row: dict[str, Any]) -> dict[str, Any]:
    raw_p = float(row.get("pressure_pct", row.get("pct", 0.0)) or 0.0)
    with _mem_cache_lock:
        if key not in _mem_ewma_pressure and len(_mem_ewma_pressure) >= 16:
            _mem_ewma_pressure.pop(next(iter(_mem_ewma_pressure)))
        prev = _mem_ewma_pressure.get(key)
        smoothed = raw_p if prev is None else (0.35 * raw_p + 0.65 * prev)
        _mem_ewma_pressure[key] = smoothed
    row["smoothed_pressure_pct"] = round(smoothed, 1)
    return row


def read_container_memory(
    *,
    cgroup_v2_dir: str = "/sys/fs/cgroup",
    cgroup_v1_dir: str = "/sys/fs/cgroup/memory",
    require_explicit_limit: bool = False,
    cache_ttl_s: float = 0.0,
) -> dict[str, Any]:
    """Read container memory (cgroup v2/v1, then host fallback).

    For an optional resource expansion, require an actual finite cgroup limit
    and do not give credit for reclaimable cache or unavailable host memory.
    """
    cache_key = (cgroup_v2_dir, cgroup_v1_dir, bool(require_explicit_limit))
    now_mono = time.monotonic()
    use_cache = (
        cache_ttl_s > 0.0
        and _read_first_line is _DEFAULT_READ_FIRST_LINE
        and _read_cgroup_stat_value is _DEFAULT_READ_CGROUP_STAT_VALUE
        and _resolve_self_cgroup_dirs is _DEFAULT_RESOLVE_SELF_CGROUP_DIRS
    )
    if use_cache:
        with _mem_cache_lock:
            cached = _mem_cache.get(cache_key)
            if cached is not None and (now_mono - cached[0]) < cache_ttl_s:
                return dict(cached[1])

    vm = psutil.virtual_memory()
    host_total = max(1, int(getattr(vm, "total", 0) or 1))
    host_used = max(0, int(getattr(vm, "used", 0) or 0))
    host_avail = max(0, int(getattr(vm, "available", max(0, host_total - host_used)) or 0))

    v2_root = cgroup_v2_dir
    cgroup_v2_dir, cgroup_v1_dir = _resolve_self_cgroup_dirs(cgroup_v2_dir, cgroup_v1_dir)

    # 1. cgroup v2: each finite ancestor constrains the worker, including
    # memory consumed by sibling jobs. The effective headroom is the smallest
    # remaining budget, not simply the leaf's memory.max (which can be "max").
    v2_paths = [cgroup_v2_dir]
    if v2_root == "/sys/fs/cgroup":
        directory = os.path.normpath(cgroup_v2_dir)
        if directory == v2_root or directory.startswith(v2_root + os.sep):
            v2_paths = [directory]
            while directory != v2_root:
                directory = os.path.dirname(directory)
                v2_paths.append(directory)
        else:
            v2_paths = [v2_root]

    finite_v2 = []
    unlimited_v2 = None
    for directory in v2_paths:
        v2_cur_raw = _read_first_line(os.path.join(directory, "memory.current"))
        v2_max_raw = _read_first_line(os.path.join(directory, "memory.max"))
        if v2_cur_raw is None or v2_max_raw is None:
            continue
        try:
            raw_used_b = max(0, int(v2_cur_raw))
            stat_map = _read_cgroup_stat_map(os.path.join(directory, "memory.stat"))
            inactive_file = stat_map["inactive_file"]
            used_b = max(0, raw_used_b - inactive_file)
            parsed_lim = 0 if v2_max_raw.lower() == "max" else int(v2_max_raw)
            finite_limit = 0 < parsed_lim < _UNLIMITED_MEM_THRESHOLD
            if require_explicit_limit and not finite_limit:
                continue
            limit_b = max(1, min(parsed_lim, host_total) if finite_limit else host_total)
            if require_explicit_limit:
                effective_used = raw_used_b
                free_b = min(max(0, limit_b - raw_used_b), host_avail)
            else:
                effective_used = used_b
                free_b = min(max(0, limit_b - used_b), host_avail)
            pct = min(100.0, max(0.0, (effective_used / limit_b) * 100.0))
            events = _read_cgroup_stat_map(
                os.path.join(directory, "memory.events"),
                ("high", "max", "oom", "oom_kill"),
            )
            peak_b = _read_optional_int(os.path.join(directory, "memory.peak"))
            swap_b = _read_optional_int(os.path.join(directory, "memory.swap.current"))
            psi = _read_cgroup_pressure(os.path.join(directory, "memory.pressure"))
            row = {
                "used_bytes": effective_used,
                "raw_used_bytes": raw_used_b,
                "limit_bytes": limit_b,
                "free_bytes": free_b,
                "available_bytes": free_b,
                "available_mb": round(free_b / (1024 * 1024), 1),
                "pct": round(pct, 1),
                "source": "cgroup_v2",
                "explicit_limit": finite_limit,
                "stat_complete": bool(stat_map.pop("_complete", 1)),
                "stat": stat_map,
                "events": events,
                "peak_bytes": peak_b,
                "swap_bytes": swap_b,
                "psi": psi,
            }
            if finite_limit:
                finite_v2.append(row)
            elif unlimited_v2 is None:
                unlimited_v2 = row
        except (ValueError, TypeError):
            continue
    result: dict[str, Any] | None = None
    if finite_v2:
        # Peak allocation is bounded by the smallest configured limit, even
        # when a larger ancestor is the current free-memory bottleneck.
        row = dict(min(finite_v2, key=lambda r: r["available_bytes"]))
        row["effective_limit_bytes"] = min(item["limit_bytes"] for item in finite_v2)
        # Percentage-based admission guards also need the most saturated
        # ancestor, which may not be the absolute free-memory bottleneck.
        row["pressure_pct"] = max(item["pct"] for item in finite_v2)
        result = _attach_smoothed_pressure(cache_key, row)
    elif unlimited_v2 is not None:
        result = _attach_smoothed_pressure(cache_key, dict(unlimited_v2))

    # 2. cgroup v1: memory.usage_in_bytes - total_inactive_file & memory.limit_in_bytes
    if result is None:
        v1_cur_raw = _read_first_line(os.path.join(cgroup_v1_dir, "memory.usage_in_bytes"))
        v1_max_raw = _read_first_line(os.path.join(cgroup_v1_dir, "memory.limit_in_bytes"))
        if v1_cur_raw is not None and v1_max_raw is not None:
            try:
                raw_used_b = max(0, int(v1_cur_raw))
                inactive_file = _read_cgroup_stat_value(
                    os.path.join(cgroup_v1_dir, "memory.stat"), "total_inactive_file"
                )
                used_b = max(0, raw_used_b - inactive_file)
                parsed_lim = int(v1_max_raw)
                finite_limit = 0 < parsed_lim < _UNLIMITED_MEM_THRESHOLD
                if require_explicit_limit and not finite_limit:
                    raise ValueError("No explicit cgroup v1 memory limit")
                limit_b = parsed_lim if finite_limit else host_total
                limit_b = max(1, min(limit_b, host_total) if limit_b >= host_total else limit_b)
                if require_explicit_limit:
                    effective_used = raw_used_b
                    free_b = min(max(0, limit_b - raw_used_b), host_avail)
                else:
                    effective_used = used_b
                    free_b = min(max(0, limit_b - used_b), host_avail)
                pct = min(100.0, max(0.0, (effective_used / limit_b) * 100.0))
                result = _attach_smoothed_pressure(
                    cache_key,
                    {
                        "used_bytes": effective_used,
                        "raw_used_bytes": raw_used_b,
                        "limit_bytes": limit_b,
                        "free_bytes": free_b,
                        "available_bytes": free_b,
                        "available_mb": round(free_b / (1024 * 1024), 1),
                        "pct": round(pct, 1),
                        "source": "cgroup_v1",
                        "explicit_limit": finite_limit,
                    },
                )
            except (ValueError, TypeError):
                pass

    # 3. Host fallback via psutil
    if result is None:
        pct = float(getattr(vm, "percent", round((host_used / host_total) * 100.0, 1)))
        result = _attach_smoothed_pressure(
            cache_key,
            {
                "used_bytes": host_used,
                "limit_bytes": host_total,
                "free_bytes": host_avail,
                "available_bytes": host_avail,
                "available_mb": round(host_avail / (1024 * 1024), 1),
                "pct": round(pct, 1),
                "source": "host",
                "explicit_limit": False,
            },
        )

    if use_cache:
        with _mem_cache_lock:
            if cache_key not in _mem_cache and len(_mem_cache) >= 16:
                _mem_cache.pop(next(iter(_mem_cache)))
            _mem_cache[cache_key] = (now_mono, dict(result))
    return result


def _read_proc_smaps_rollup(pid: int) -> dict[str, int]:
    """Read Linux `/proc/<pid>/smaps_rollup` memory metrics in bytes, with statm/psutil fallback."""
    keys = ("Rss", "Pss", "Private_Clean", "Private_Dirty", "Anonymous", "SwapPss")
    out: dict[str, int] = {}
    rollup_path = f"/proc/{pid}/smaps_rollup"
    try:
        with open(rollup_path, "r", encoding="utf-8") as fh:
            for line in fh:
                if ":" not in line:
                    continue
                k, rest = line.split(":", 1)
                if k in keys:
                    parts = rest.split()
                    if parts:
                        out[k] = max(0, int(parts[0])) * 1024
        if out:
            for k in keys:
                out.setdefault(k, 0)
            return out
    except (OSError, ValueError):
        pass
    try:
        with open(f"/proc/{pid}/statm", "r", encoding="utf-8") as fh:
            parts = fh.readline().split()
            if len(parts) >= 2:
                page_size = os.sysconf("SC_PAGE_SIZE")
                rss = max(0, int(parts[1])) * page_size
                return {
                    "Rss": rss,
                    "Pss": 0,
                    "Private_Clean": 0,
                    "Private_Dirty": 0,
                    "Anonymous": 0,
                    "SwapPss": 0,
                }
    except (OSError, ValueError, AttributeError):
        pass
    try:
        rss = int(psutil.Process(pid).memory_info().rss)
        return {
            "Rss": max(0, rss),
            "Pss": 0,
            "Private_Clean": 0,
            "Private_Dirty": 0,
            "Anonymous": 0,
            "SwapPss": 0,
        }
    except (psutil.Error, OSError, ValueError):
        return {k: 0 for k in keys}


def read_process_tree_memory(root_pid: int | None = None) -> dict[str, Any]:
    """Read memory breakdown for `main` plus recursive child subprocesses."""
    pid = os.getpid() if root_pid is None else int(root_pid)
    main_mem = _read_proc_smaps_rollup(pid)
    main_info = {"pid": pid, "name": "main", **main_mem}
    children_rows: list[dict[str, Any]] = []
    totals = dict(main_mem)
    try:
        root_proc = psutil.Process(pid)
        for child in root_proc.children(recursive=True):
            try:
                cpid = child.pid
                cname = child.name()
                cmem = _read_proc_smaps_rollup(cpid)
                children_rows.append({"pid": cpid, "name": cname, **cmem})
                for k, v in cmem.items():
                    totals[k] = totals.get(k, 0) + v
            except (psutil.Error, OSError):
                continue
    except (psutil.Error, OSError):
        pass
    children_rows.sort(key=lambda r: r.get("Rss", 0), reverse=True)
    return {
        "main": main_info,
        "children": children_rows,
        "totals": totals,
    }


def _try_malloc_trim() -> bool:
    """Call glibc `malloc_trim(0)` on Linux glibc, safe no-op elsewhere."""
    global _libc_handle
    if os.name != "nt" and os.uname().sysname.lower() != "linux":
        return False
    if os.name == "nt":
        return False
    with _libc_lock:
        if _libc_handle is False:
            try:
                lib = ctypes.CDLL("libc.so.6")
                if hasattr(lib, "malloc_trim"):
                    lib.malloc_trim.argtypes = [ctypes.c_size_t]
                    lib.malloc_trim.restype = ctypes.c_int
                    _libc_handle = lib
                else:
                    _libc_handle = None
            except OSError:
                _libc_handle = None
        lib = _libc_handle
    if lib is None:
        return False
    try:
        return bool(lib.malloc_trim(0))
    except Exception:
        return False


def _self_rss_bytes() -> int:
    try:
        return int(_read_proc_smaps_rollup(os.getpid()).get("Rss", 0))
    except Exception:
        return 0


def reclaim_memory(reason: str = "") -> dict[str, Any]:
    """Run safe memory reclamation: drop pressure caches, `gc.collect()`, and glibc `malloc_trim(0)`."""
    before = _self_rss_bytes()
    undo_cleared = False
    try:
        from bot.utils.queue_query import clear_undo_snapshot_on_pressure

        undo_cleared = clear_undo_snapshot_on_pressure(80.0)
    except Exception:
        pass
    try:
        from bot.web.media import prune_transient_caches

        prune_transient_caches()
    except Exception:
        pass
    collected = 0
    try:
        collected = gc.collect()
    except Exception:
        pass
    trimmed = _try_malloc_trim()
    after = _self_rss_bytes()
    return {
        "reason": str(reason or ""),
        "collected": int(collected),
        "malloc_trimmed": bool(trimmed),
        "undo_cleared": bool(undo_cleared),
        "rss_before_bytes": before,
        "rss_after_bytes": after,
        "freed_bytes": max(0, before - after),
    }


def read_process_counts(proc_self="/proc/self") -> tuple[int | None, int | None]:
    """Count direct children across Linux threads and this process's open descriptors."""
    from pathlib import Path

    root = Path(proc_self)
    try:
        children = set()
        with os.scandir(root / "task") as threads:
            for thread in threads:
                try:
                    with open(Path(thread.path) / "children", encoding="ascii") as stream:
                        children.update(stream.read().split())
                except FileNotFoundError:
                    continue
        child_count = len(children)
    except OSError:
        child_count = None
    try:
        with os.scandir(root / "fd") as descriptors:
            fd_count = sum(1 for _ in descriptors)
        if str(root) == "/proc/self":
            fd_count = max(0, fd_count - 1)  # Exclude the directory iterator itself.
    except OSError:
        fd_count = None
    return child_count, fd_count


def is_low_ram_container() -> bool:
    """Return True on Railway or when an explicit cgroup memory limit is <= 1 GiB."""
    if getattr(conf, "IS_RAILWAY", False):
        return True
    try:
        mem = read_container_memory(require_explicit_limit=True, cache_ttl_s=0.5)
        lim = mem.get("effective_limit_bytes") or mem.get("limit_bytes")
        return bool(isinstance(lim, (int, float)) and 0 < lim <= (1024**3))
    except Exception:
        return False


def should_serialize_stage3() -> bool:
    """Return True when Stage 3 heavy FFmpeg/Pillow work should serialize and gate on RAM."""
    from bot.utils.encode_ram_state import overlap_state

    state = overlap_state()
    return state == "PRESSURE" or (state != "LOW_USAGE" and is_low_ram_container())


def _norm_cache_advice_key(path: str) -> str:
    try:
        return os.path.normcase(os.path.abspath(path))
    except OSError:
        return str(path)


@dataclass(slots=True)
class Stage3CacheAdvice:
    """Advisory clean page-cache eviction state for a completed job's local files."""

    output_path: str = ""
    attempted: bool = False
    paths: tuple[str, ...] = ()
    _advised_keys: set[str] = field(default_factory=set, init=False, repr=False)

    def __post_init__(self) -> None:
        raw: list[str] = []
        if self.output_path:
            raw.append(str(self.output_path))
        if isinstance(self.paths, str):
            if self.paths:
                raw.append(self.paths)
        elif self.paths:
            for item in self.paths:
                if item:
                    raw.append(str(item))
        deduped: list[str] = []
        seen: set[str] = set()
        for p in raw:
            p_str = str(p).strip()
            if not p_str:
                continue
            key = _norm_cache_advice_key(p_str)
            if key not in seen:
                seen.add(key)
                deduped.append(p_str)
        self.paths = tuple(deduped)
        if not self.output_path and self.paths:
            self.output_path = self.paths[0]
        if self.attempted:
            self._advised_keys.update(_norm_cache_advice_key(p) for p in self.paths)

    def add_paths(self, *extra_paths: str | None) -> bool:
        """Append unique local file paths not yet tracked; newly added paths remain pending."""
        existing = list(self.paths)
        seen = {_norm_cache_advice_key(p) for p in existing}
        added = False
        for item in extra_paths:
            if not item:
                continue
            p_str = str(item).strip()
            if not p_str:
                continue
            key = _norm_cache_advice_key(p_str)
            if key not in seen:
                seen.add(key)
                existing.append(p_str)
                added = True
        if added:
            self.paths = tuple(existing)
            if not self.output_path and self.paths:
                self.output_path = self.paths[0]
        return added

    def pending_paths(self) -> tuple[str, ...]:
        """Return paths not yet advised; respects manual attempted=False or reset()."""
        if not self.paths:
            return ()
        if not self.attempted:
            self._advised_keys.clear()
            return self.paths
        return tuple(p for p in self.paths if _norm_cache_advice_key(p) not in self._advised_keys)

    def mark_advised(self, advised: tuple[str, ...] | list[str]) -> None:
        """Record paths as advised and set attempted=True."""
        for p in advised:
            if p:
                self._advised_keys.add(_norm_cache_advice_key(str(p)))
        if self._advised_keys or self.paths:
            self.attempted = True

    def reset(self) -> None:
        """Allow a subsequent priority gate (e.g. gallery after failed shared pool) to re-advise."""
        self.attempted = False
        self._advised_keys.clear()


STAGE3_DEGRADED_CRITICAL_PCT = 88.0
STAGE3_DEGRADED_UNVERIFIED_MAX_PCT = 85.0
STAGE3_DEGRADED_MIN_AVAIL_BYTES = 128 << 20  # 128 MiB
STAGE3_DEGRADED_MAX_ANON_PCT = 72.0
STAGE3_DEGRADED_MIN_ANON_HEADROOM_BYTES = 256 << 20  # 256 MiB


def _stage3_file_cache_dominates(mem: dict[str, Any]) -> bool:
    # Only request reclamation when measured file pages, excluding shared
    # memory, dominate anonymous RAM. Size here is NOT an admission credit.
    stat = mem.get("stat")
    if mem.get("source") != "cgroup_v2" or not isinstance(stat, dict):
        return False
    file_bytes, anon, shmem = (stat.get(key) for key in ("file", "anon", "shmem"))
    if not all(type(v) is int and v >= 0 for v in (file_bytes, anon, shmem)):
        return False
    return file_bytes - shmem >= max(128 << 20, anon)


def _stage3_can_run_degraded(mem: dict[str, Any]) -> bool:
    """Return True only when RAM pressure is moderate/cache-dominated and safe for 1-frame sequential FFmpeg.

    Hard-blocks on critical total pressure (>= 88%), low available memory (< 128 MiB),
    or high non-reclaimable anonymous/shared memory pressure.
    """
    pct = float(mem.get("pressure_pct", mem.get("pct", 0.0)) or 0.0)
    avail = mem.get("available_bytes")
    if avail is None:
        avail = mem.get("free_bytes")
    if not math.isfinite(pct) or pct >= STAGE3_DEGRADED_CRITICAL_PCT:
        return False
    avail_int: int | None = None
    if avail is not None:
        try:
            avail_int = int(avail)
        except (TypeError, ValueError):
            return False
        if avail_int < STAGE3_DEGRADED_MIN_AVAIL_BYTES:
            return False

    stat = mem.get("stat")
    if isinstance(stat, dict) and type(stat.get("anon")) is int and stat["anon"] >= 0:
        anon = stat["anon"]
        shmem = stat.get("shmem") if (type(stat.get("shmem")) is int and stat["shmem"] >= 0) else 0
        non_reclaimable = anon + shmem
        limit = mem.get("effective_limit_bytes") or mem.get("limit_bytes")
        est_limit: int | None = None
        if isinstance(limit, (int, float)) and not isinstance(limit, bool) and limit > 0:
            est_limit = int(limit)
        elif avail_int is not None and 0.0 < pct < 100.0:
            est_limit = int(round(avail_int / (1.0 - (pct / 100.0))))
        if est_limit and est_limit > 0:
            anon_pct = (non_reclaimable / est_limit) * 100.0
            if anon_pct >= STAGE3_DEGRADED_MAX_ANON_PCT:
                return False
            if (est_limit - non_reclaimable) < STAGE3_DEGRADED_MIN_ANON_HEADROOM_BYTES:
                return False
            return True
        file_b = stat.get("file") if (type(stat.get("file")) is int and stat["file"] >= 0) else 0
        if pct >= 80.0 and non_reclaimable > max(0, file_b - shmem):
            return False
        return pct < STAGE3_DEGRADED_UNVERIFIED_MAX_PCT

    # Without cgroup v2 stat breakdown, cap degraded mode strictly below 85%.
    return pct < STAGE3_DEGRADED_UNVERIFIED_MAX_PCT


def _format_stage3_mem_breakdown(mem: dict[str, Any]) -> str:
    stat = mem.get("stat") or {}
    if isinstance(stat, dict) and (stat.get("anon") or stat.get("file")):
        return " " + " ".join(
            f"{key}={stat[key] / (1024**2):.1f}MiB"
            for key in ("anon", "file", "inactive_file", "shmem")
            if type(stat.get(key)) in (int, float) and stat[key] >= 0
        )
    return ""


async def wait_for_stage3_ram_gate(
    label: str,
    *,
    max_wait_s: float = 20.0,
    poll_s: float = 2.0,
    cache_advice: Stage3CacheAdvice | None = None,
    allow_degraded: bool = False,
) -> bool | str:
    """On constrained containers, check fresh memory before optional Stage 3 work.

    Returns:
        - `True`: healthy headroom for full-budget Stage 3 work.
        - `"degraded"`: (only when `allow_degraded=True`) moderate/cache-dominated pressure
          that is safe for bounded single-frame sequential gallery extraction.
        - `False`: tight or OOM-critical pressure; defer the task.
    """
    import asyncio
    import logging

    if not await asyncio.to_thread(should_serialize_stage3) and not await asyncio.to_thread(is_low_ram_container):
        return True

    log = logging.getLogger(__name__)
    deadline = time.monotonic() + max(0.0, float(max_wait_s))
    waited = False
    trim_attempted = False
    trim_before = None
    cache_before = None
    while True:
        # Lack of an encoder is not proof of free RAM: an STT worker, a
        # prior file cache burst, or another stage may still own the budget.
        mem = await asyncio.to_thread(read_container_memory, require_explicit_limit=True)
        pct = float(mem.get("pressure_pct", mem.get("pct", 0.0)) or 0.0)
        avail = mem.get("available_bytes")
        if avail is None:
            avail = mem.get("free_bytes")
        tight = pct >= 70.0 or (avail is not None and int(avail) < (256 << 20))
        if trim_before is not None:
            # This is an observation, not attribution to malloc_trim:
            # other workers may release memory during the same interval.
            log.info(
                "[Stage3Gate] %s allocator trim recheck: RAM %.1f%% -> %.1f%%",
                label, trim_before, pct,
            )
            trim_before = None
        if cache_before is not None:
            log.info(
                "[Stage3Gate] %s output cache advice recheck: RAM %.1f%% -> %.1f%%",
                label, cache_before, pct,
            )
            cache_before = None
        if not tight:
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            breakdown = _format_stage3_mem_breakdown(mem)
            avail_label = round(int(avail) / (1024 * 1024), 1) if avail is not None else "?"
            if allow_degraded and _stage3_can_run_degraded(mem):
                log.info(
                    "[Stage3Gate] Allowing %s in low-RAM degraded mode (%.1f%%, avail=%s MiB)%s",
                    label,
                    pct,
                    avail_label,
                    breakdown,
                )
                return "degraded"
            log.warning(
                "[Stage3Gate] Deferring %s: high RAM (%.1f%%, avail=%s MiB)%s",
                label,
                pct,
                avail_label,
                breakdown,
            )
            return False
        if not trim_attempted:
            # Uploaded/processed data can leave unused glibc heap pages in
            # the parent. Ask the allocator to return only free pages before
            # passively waiting; never clear application caches or credit
            # an estimated amount of RAM. The next iteration reads the same
            # strict cgroup headroom again, even if malloc_trim reports success.
            trim_attempted = True
            trim_before = pct
            try:
                await asyncio.to_thread(_try_malloc_trim)
            except Exception:
                pass
            continue
        pending_paths = cache_advice.pending_paths() if cache_advice is not None else ()
        if pending_paths and _stage3_file_cache_dominates(mem):
            # Request only clean cache eviction for completed job files (no sync,
            # no data changes). Track advised paths so newly added paths can be
            # advised cleanly without repeating already-evicted files.
            from bot.utils.file_io import advise_clean_file_cache, file_io

            cache_advice.mark_advised(pending_paths)
            cache_before = pct
            for path in pending_paths:
                try:
                    await file_io(advise_clean_file_cache, path)
                except Exception:
                    pass
            continue
        if not waited:
            log.info(
                "[Stage3Gate] Waiting briefly before %s (%.1f%% RAM)",
                label,
                pct,
            )
            waited = True
        await asyncio.sleep(min(poll_s, remaining))


def _cpu_v2_paths(root: str) -> list[str]:
    """Return current cgroup's v2 path then its ancestors under the mount."""
    # Explicit directories are used by embedders and tests; keep them exact.
    if root != "/sys/fs/cgroup":
        return [root]
    try:
        with open("/proc/self/cgroup", encoding="utf-8") as fh:
            for line in fh:
                parts = line.strip().split(":", 2)
                if len(parts) != 3 or parts[1]:
                    continue
                relative = parts[2].strip("/")
                if not relative:
                    break
                folders = relative.split("/")
                if any(part in ("", ".", "..") for part in folders):
                    break
                return [os.path.join(root, *folders[:depth]) for depth in range(len(folders), 0, -1)] + [root]
    except OSError:
        pass
    return [root]


def read_container_vcpus(
    *,
    cgroup_v2_dir: str = "/sys/fs/cgroup",
    cgroup_v1_dir: str = "/sys/fs/cgroup/cpu",
) -> float:
    """Return the usable CPU budget, bounded by quota and process affinity."""
    # The quota sets CPU time, not the number of permitted logical CPUs.
    # A smaller cpuset/affinity mask must also bound FFmpeg helper threads.
    try:
        available = len(os.sched_getaffinity(0))
    except (AttributeError, OSError, ValueError):
        try:
            available = getattr(os, "process_cpu_count", lambda: None)() or 0
        except (OSError, ValueError):
            available = 0
    host_cpus = float(os.cpu_count() or available or 2)
    usable_cpus = min(host_cpus, float(available)) if available > 0 else host_cpus

    # 1. cgroup v2: a parent can constrain a leaf with an unlimited quota.
    limits = []
    for directory in _cpu_v2_paths(cgroup_v2_dir):
        v2_cpu = _read_first_line(os.path.join(directory, "cpu.max"))
        if v2_cpu:
            parts = v2_cpu.split()
            if len(parts) >= 2 and parts[0].lower() != "max":
                try:
                    quota = int(parts[0])
                    period = int(parts[1])
                    if quota > 0 and period > 0:
                        limits.append(quota / period)
                except (ValueError, TypeError):
                    pass
    if limits:
        return min(usable_cpus, *limits)

    # 2. cgroup v1: cpu.cfs_quota_us & cpu.cfs_period_us
    v1_quota = _read_first_line(os.path.join(cgroup_v1_dir, "cpu.cfs_quota_us"))
    v1_period = _read_first_line(os.path.join(cgroup_v1_dir, "cpu.cfs_period_us"))
    if v1_quota is not None and v1_period is not None:
        try:
            quota = int(v1_quota)
            period = int(v1_period)
            if quota > 0 and period > 0:
                return min(usable_cpus, quota / period)
        except (ValueError, TypeError):
            pass

    return max(1.0, usable_cpus)


def _read_cgroup_cpu_usage_usec(
    *,
    cgroup_v2_dir: str = "/sys/fs/cgroup",
    cgroup_v1_dir: str = "/sys/fs/cgroup/cpuacct",
) -> int | None:
    """Read cumulative container CPU usage in microseconds (cgroup v2 `cpu.stat` or v1 `cpuacct.usage`)."""
    # Use the process's own counter, not its parent's cumulative CPU use.
    # If the self path is unavailable in a namespaced mount, fall back to the
    # mount root rather than interpreting other jobs' sibling counters.
    v2_paths = _cpu_v2_paths(cgroup_v2_dir)
    for directory in dict.fromkeys((v2_paths[0], cgroup_v2_dir)):
        v2_stat = os.path.join(directory, "cpu.stat")
        try:
            if os.path.isfile(v2_stat):
                with open(v2_stat, "r", encoding="utf-8") as fh:
                    for line in fh:
                        parts = line.split()
                        if len(parts) >= 2 and parts[0] == "usage_usec":
                            return max(0, int(parts[1]))
        except (OSError, ValueError, TypeError):
            pass

    v1_candidates = [os.path.join(cgroup_v1_dir, "cpuacct.usage")]
    if cgroup_v1_dir == "/sys/fs/cgroup/cpuacct":
        v1_candidates.append("/sys/fs/cgroup/cpu,cpuacct/cpuacct.usage")
    for v1_path in v1_candidates:
        raw = _read_first_line(v1_path)
        if raw is not None:
            try:
                return max(0, int(raw) // 1000)
            except (ValueError, TypeError):
                pass
    return None


def read_container_cpu_percent(
    vcpus: float | None = None,
    *,
    cgroup_v2_dir: str = "/sys/fs/cgroup",
    cgroup_v1_dir: str = "/sys/fs/cgroup/cpuacct",
) -> float:
    """Sample container cgroup CPU% (`usage_usec` delta vs monotonic clock & vCPU quota), with primed psutil fallback."""
    eff_vcpus = float(vcpus) if vcpus is not None else read_container_vcpus(cgroup_v2_dir=cgroup_v2_dir)
    if not math.isfinite(eff_vcpus) or eff_vcpus <= 0:
        eff_vcpus = 1.0
    key = (cgroup_v2_dir, cgroup_v1_dir)
    # Serialize counter reads with baseline updates: two concurrent callers
    # must not install samples in reverse order.
    with _cpu_sample_lock:
        usage_usec = _read_cgroup_cpu_usage_usec(cgroup_v2_dir=cgroup_v2_dir, cgroup_v1_dir=cgroup_v1_dir)
        if usage_usec is not None:
            now = time.monotonic()
            if key not in _prev_cpu_samples and len(_prev_cpu_samples) >= 16:
                _prev_cpu_samples.pop(next(iter(_prev_cpu_samples)))
            prev = _prev_cpu_samples.get(key)
            if prev is None or usage_usec < prev[0] or now < prev[1]:
                _prev_cpu_samples[key] = (usage_usec, now, None)
                return 0.0
            prev_usec, prev_ts, cores = prev
            dt = now - prev_ts
            if dt >= 0.001:
                cores = (usage_usec - prev_usec) / (dt * 1_000_000.0)
                _prev_cpu_samples[key] = (usage_usec, now, cores)
            # Keep the baseline on closely spaced reads. Reuse only the
            # last measured cgroup rate, not an unrelated host CPU reading.
            if cores is None:
                return 0.0
            return round(min(100.0, max(0.0, cores / eff_vcpus * 100.0)), 1)

    try:
        return round(min(100.0, max(0.0, float(psutil.cpu_percent(interval=None)))), 1)
    except Exception:
        return 0.0


def _prime_cpu_counters() -> None:
    """Prime psutil and default cgroup CPU baselines at import time so first `/health` has a real delta."""
    try:
        psutil.cpu_percent(interval=None)
    except Exception:
        pass
    try:
        usage_usec = _read_cgroup_cpu_usage_usec()
        if usage_usec is not None:
            with _cpu_sample_lock:
                _prev_cpu_samples[("/sys/fs/cgroup", "/sys/fs/cgroup/cpuacct")] = (
                    usage_usec,
                    time.monotonic(),
                    None,
                )
    except Exception:
        pass


_prime_cpu_counters()


def collect_health_snapshot() -> dict[str, Any]:
    """Gather a live point-in-time operational snapshot for `/health` and `/digest`."""
    mem = read_container_memory()
    vcpus = read_container_vcpus()
    cpu_pct = read_container_cpu_percent(vcpus)

    try:
        d_tot, d_used, d_free = shutil.disk_usage(".")
        disk_pct = round((d_used / d_tot) * 100.0, 1) if d_tot > 0 else 0.0
    except Exception:
        d_tot, d_used, d_free, disk_pct = 0, 0, 0, 0.0

    # Active FFmpeg encoders
    active_encoders = []
    try:
        from bot.workers.encoders.encode import get_all_active_encoders

        for enc in get_all_active_encoders():
            st = getattr(enc, "_progress_state", None)
            fps = getattr(st, "fps", None) if st is not None else None
            speed = getattr(st, "speed_factor", None) if st is not None else None
            if speed is None and st is not None:
                raw_spd = getattr(st, "speed_str", None)
                speed = str(raw_spd).strip() if raw_spd else None
            out_f = getattr(enc, "_output_file", None) or getattr(enc, "_input_file", None) or "encode"
            active_encoders.append(
                {
                    "name": os.path.basename(str(out_f)),
                    "fps": fps,
                    "speed": speed,
                    "paused": bool(getattr(enc, "_is_paused", False)),
                }
            )
    except Exception:
        pass

    # AIMD & Transfer Throughput
    media_status: dict[str, Any] = {}
    try:
        from bot.utils.tg_gate import tg_media_gate

        media_status = tg_media_gate.get_status()
    except Exception:
        media_status = {}

    # PrefetchManager
    prefetch_ready = 0
    prefetch_inflight = 0
    try:
        from bot.workers.downloaders.dl_helpers import prefetch_manager

        pm_st = prefetch_manager.get_status()
        prefetch_ready = int(pm_st.get("ready_count", 0))
        prefetch_inflight = int(pm_st.get("in_flight_count", 0))
    except Exception:
        pass

    # Stage 3 Upload Pipeline Worker
    upload_worker_status: dict[str, Any] = {
        "enabled": bool(getattr(_bot, "pipeline_overlap", getattr(conf, "PIPELINE_OVERLAP", False))),
        "state": "idle",
        "active_name": None,
        "active_queue_id": None,
        "queued_count": 0,
        "in_flight_count": 0,
    }
    try:
        from bot.workers.auto.pipeline import upload_pipeline

        upload_worker_status = upload_pipeline.get_status()
    except Exception:
        pass

    # Queue & ETA (snapshot safely before reading in worker threads)
    q_raw = getattr(_bot, "queue", None)
    q_map = (q_raw.copy() if hasattr(q_raw, "copy") else dict(q_raw)) if q_raw else {}
    q_len = len(q_map)
    q_eta_str = "00:00:00"
    q_finish_clock = "-"
    q_approx = False
    if q_len > 0:
        try:
            from bot.utils.queue_utils import estimate_queue_totals

            qt = estimate_queue_totals(q_map)
            q_eta_str = qt.get("eta_str", "00:00:00")
            q_finish_clock = qt.get("finish_clock", "-")
            q_approx = bool(qt.get("approx", False))
        except Exception:
            pass

    # Error ring count
    err_ring_count = 0
    try:
        from bot.utils.log_utils import get_recent_error_logs

        err_ring_count = len(get_recent_error_logs(limit=100))
    except Exception:
        pass

    # DB & Window & Failed & FloodWait Storm Cushion
    db_mode = "MongoDB" if getattr(conf, "DATABASE_URL", None) else "SQLite / Local"
    win_cfg = getattr(_bot, "encode_window", None)
    failed_raw = getattr(_bot, "failed_jobs", None)
    failed_count = len(failed_raw or ())
    flood_storm = {"active": False, "remaining_s": 0.0, "recent_events": 0, "activations": 0}
    try:
        from bot.utils.tg_gate import tg_gate

        flood_storm = tg_gate.get_flood_storm_status()
    except Exception:
        pass

    from bot.utils.encode_ram_state import snapshot

    return {
        "encode_ram": dict(snapshot()),
        "uptime_s": max(0.0, time.time() - botStartTime),
        "memory": mem,
        "vcpus": vcpus,
        "cpu_pct": round(cpu_pct, 1),
        "disk": {
            "total_bytes": d_tot,
            "used_bytes": d_used,
            "free_bytes": d_free,
            "pct": disk_pct,
        },
        "active_encoders": active_encoders,
        "upload_worker": upload_worker_status,
        "media": media_status,
        "prefetch": {"ready": prefetch_ready, "inflight": prefetch_inflight},
        "queue": {
            "count": q_len,
            "pending": max(0, q_len - 1),
            "eta_str": q_eta_str,
            "finish_clock": q_finish_clock,
            "approx": q_approx,
        },
        "failed_count": failed_count,
        "error_ring_count": err_ring_count,
        "db_mode": db_mode,
        "window": (win_cfg.copy() if hasattr(win_cfg, "copy") else dict(win_cfg)) if isinstance(win_cfg, dict) else None,
        "flood_storm": flood_storm,
        "paused": bool(getattr(_bot, "paused", None)),
    }


def render_health_card() -> tuple[str, list[list[Any]]]:
    """Build compact HTML `/health` operational dashboard and Refresh button."""
    snap = collect_health_snapshot()
    mem = snap["memory"]
    disk = snap["disk"]
    media = snap["media"] or {}
    t_stats = media.get("transport_stats") or {}
    tp = media.get("throughput") or {}
    q = snap["queue"]

    ram_bar = render_progress_bar(mem["pct"], width=8)
    disk_bar = render_progress_bar(disk["pct"], width=8)
    cpu_bar = render_progress_bar(snap["cpu_pct"], width=8)

    ram_used = get_readable_file_size(mem["used_bytes"]) or "0 B"
    ram_lim = get_readable_file_size(mem["limit_bytes"]) or "0 B"
    disk_free = get_readable_file_size(disk["free_bytes"]) or "0 B"
    disk_tot = get_readable_file_size(disk["total_bytes"]) or "0 B"
    uptime_txt = time_formatter(snap["uptime_s"]) or "0s"

    vcpus = snap["vcpus"]
    vcpu_str = f"{int(vcpus)}" if float(vcpus).is_integer() else f"{vcpus:.1f}"

    eff_conc = media.get("effective_getfile_concurrency", "-")
    max_conc = media.get("getfile_concurrency", "-")
    dyn_iv = media.get("dynamic_getfile_interval", 0.0)
    fw_cnt = t_stats.get("floodwaits", 0)
    dc_cnt = t_stats.get("disconnects", 0)
    dl_mbps = tp.get("rolling_dl_mbps", 0.0)
    ul_mbps = tp.get("rolling_ul_mbps", 0.0)

    lines = [
        "<b>🩺 Live Bot Health &amp; Telemetry</b>",
        "",
        "<pre><code>"
        f"CPU  {cpu_bar} {snap['cpu_pct']:5.1f}% ({vcpu_str} vCPU)\n"
        f"RAM  {ram_bar} {mem['pct']:5.1f}% ({ram_used}/{ram_lim}) [{mem['source']}]\n"
        f"DISK {disk_bar} {disk['pct']:5.1f}% ({disk_free} free / {disk_tot})"
        "</code></pre>",
        f"• <b>⏱ Uptime:</b> <code>{html_escape(uptime_txt)}</code> | <b>🗄 DB:</b> <code>{html_escape(snap['db_mode'])}</code>",
    ]

    from bot.utils.host_circuit_breaker import breaker
    for circuit in breaker.snapshot()[:5]:
        lines.append(f"• {html_escape(circuit['host'])} · {circuit['state']} · {circuit['cooldown_s']}s")
    ram = snap.get("encode_ram") or {}
    if ram.get("ram_launch_tier"):
        lines.append("• Encode RAM " + html_escape(
            f"{ram['ram_launch_tier']} ({ram.get('ram_launch_reason')}) · {ram.get('ram_governor_state')} · "
            f"{ram.get('ram_effective_threads')} threads"
        ))
    # Active FFmpeg
    encs = snap["active_encoders"]
    if encs:
        enc_parts = []
        for e in encs[:2]:
            st_lbl = "⏸ Paused" if e["paused"] else "⚡ Active"
            fps_s = f"{e['fps']:.1f} fps" if isinstance(e.get("fps"), (int, float)) and e["fps"] > 0 else "…"
            raw_spd = e.get("speed")
            if isinstance(raw_spd, (int, float)) and raw_spd > 0:
                spd_s = f"{float(raw_spd):.2f}x"
            elif raw_spd:
                s_txt = str(raw_spd).strip()
                spd_s = s_txt if s_txt.lower().endswith("x") else f"{s_txt}x"
            else:
                spd_s = ""
            perf = " · ".join(x for x in (fps_s, spd_s) if x)
            enc_parts.append(f"{st_lbl} {e['name'][:34]} ({perf})")
        lines.append(f"• <b>🎬 FFmpeg:</b> <code>{html_escape('; '.join(enc_parts))}</code>")
    else:
        state_txt = "⏸ Paused" if snap["paused"] else "💤 Idle"
        lines.append(f"• <b>🎬 FFmpeg:</b> <code>{state_txt}</code>")

    # Stage 3 Upload Worker
    uw = snap.get("upload_worker") or {}
    uw_active = uw.get("active_name")
    uw_queued = int(uw.get("queued_count") or 0)
    if uw_active:
        uw_txt = f"uploading {str(uw_active)[:38]}"
        if uw_queued > 0:
            uw_txt += f" (+{uw_queued} queued)"
    elif uw_queued > 0:
        uw_txt = f"queued ({uw_queued})"
    else:
        uw_txt = "idle"
    lines.append(f"• <b>📤 Upload Worker:</b> <code>{html_escape(uw_txt)}</code>")

    # AIMD & Media Plane
    lines.append(
        f"• <b>📡 GetFile AIMD:</b> <code>{eff_conc}/{max_conc}</code> conc | "
        f"<code>{float(dyn_iv or 0.0):.3f}s</code> iv | "
        f"FW: <code>{fw_cnt}</code> | DC: <code>{dc_cnt}</code>"
    )
    per_dc = media.get("per_dc") or {}
    if len(per_dc) > 1:
        dc_summary = " · ".join(
            f"DC{dc_id}: {st.get('effective_concurrency', '?')}/{max_conc} {st.get('dynamic_interval', 0.0):.2f}s"
            for dc_id, st in sorted(per_dc.items())
        )
        lines.append(f"• <b>🌐 Active DCs:</b> <code>{html_escape(dc_summary)}</code>")
    lines.append(
        f"• <b>🚀 Throughput (10-job avg):</b> ↓ <code>{float(dl_mbps):.2f} MB/s</code> | "
        f"↑ <code>{float(ul_mbps):.2f} MB/s</code>"
    )

    # Queue & Prefetch & Window & Failures
    q_pref = "~" if q["approx"] else ""
    q_txt = (
        f"{q['count']} jobs (ETA {q_pref}{q['eta_str']} → {q['finish_clock']})"
        if q["count"] > 0
        else "Empty"
    )
    pf = snap["prefetch"]
    pf_txt = f"{pf['ready']} ready / {pf['inflight']} dl"
    from bot.workers.auto.transcode import retry_deadlines, retry_eligible_at

    now = time.time()
    deadlines = retry_deadlines(now=now)
    deferred = [retry_eligible_at(qid, deadlines) - now for qid in _bot.queue.copy()]
    waiting = [delay for delay in deferred if delay > 0]
    if waiting:
        lines.append(f"• <b>Deferred:</b> {len(waiting)} · Next eligible in {max(1, int(min(waiting)))}s")
    from bot.utils.history_utils import history_hud_snapshot
    from bot.utils.queue_intel import hud
    records, daily = history_hud_snapshot()
    lines.append(hud(records, daily))
    lines.append(f"• <b>📋 Queue:</b> <code>{html_escape(q_txt)}</code> | <b>Prefetch:</b> <code>{pf_txt}</code>")

    win = snap["window"]
    if win:
        w_state = "🟢 Open" if win.get("active") else "🌙 Closed"
        w_txt = f"{win.get('start', '?')}–{win.get('end', '?')} ({w_state})"
    else:
        w_txt = "24/7 (Off)"
    lines.append(
        f"• <b>🕒 Window:</b> <code>{html_escape(w_txt)}</code> | "
        f"<b>🚨 Failed:</b> <code>{snap['failed_count']}</code> | "
        f"<b>⚠️ Warn/Err Ring:</b> <code>{snap['error_ring_count']}</code>"
    )
    fs = snap.get("flood_storm") or {}
    if fs.get("active"):
        rem_m = max(1, int(round(float(fs.get("remaining_s") or 0.0) / 60.0)))
        lines.append(
            f"• <b>⛈ FloodWait Cushion:</b> <code>ACTIVE (~{rem_m}m left, ≥60s edits)</code>"
        )

    per_dc = media.get("per_dc") or {}
    if per_dc:
        dc_lines = []
        for dc_id, st in sorted(per_dc.items()):
            dc_lines.append(
                f"DC {dc_id}: conc={st.get('effective_concurrency', '?')}, "
                f"iv={st.get('dynamic_interval', 0.0):.3f}s, "
                f"chunks={st.get('chunks', 0)}, fw={st.get('floodwaits', 0)}, dc={st.get('disconnects', 0)}"
            )
        lines.append(expandable_quote("\n".join(dc_lines)))

    buttons = [[ui_button("🔄 Refresh Health", data="hlth_ref", style="primary")]]
    return "\n".join(lines), buttons


def current_queue_runway(throughput_stats=None, *, now=None) -> dict:
    from bot.utils.history_utils import compute_queue_runway
    from bot.utils.tg_gate import tg_gate
    from bot.workers.auto.transcode import retry_deadlines, retry_eligible_at
    from bot.workers.handlers.queue import _get_item_priority

    # Use one reference instant for retry eligibility, hybrid aging and
    # the horizon calculation, including when a digest supplies its clock.
    sampled = time.time() if now is None else now
    if isinstance(sampled, datetime):
        sampled = sampled.timestamp()
    deadlines = retry_deadlines(now=sampled)
    rows = []
    from bot.utils.queue_scheduler import mode, rank
    policy = mode(_bot)
    for qid, job in _bot.queue.copy().items():
        try:
            if job[2][4][1] is True:
                continue
        except (TypeError, IndexError, KeyError):
            continue
        # Preserve legacy pair lists as well as current dict rows. A malformed
        # restored row is an unknown job, not a failure of the entire runway.
        # Snapshot before projecting because the digest may use a thread.
        try:
            meta = dict(_bot.queue_meta.get(qid) or {})
        except (TypeError, ValueError):
            meta = {}
        meta["eligible_at"] = retry_eligible_at(qid, deadlines)
        if meta.get("host_paused"):
            continue
        extra = {k: meta[k] for k in ("height", "codec", "vcodec") if k in meta}
        # FIFO also selects the highest-priority ready job; FIFO order is
        # only the tie-breaker within its priority tier.
        priority = -_get_item_priority(_bot.queue_meta, qid)
        extra["order"] = priority if policy == "fifo" else (priority, rank(meta, policy, sampled))
        rows.append({
            **extra,
            "eligible_at": meta.get("eligible_at"),
            "size_bytes": meta.get("size_bytes"),
            "media_seconds": meta.get("media_seconds"),
            "preset": meta.get("preset"),
        })
    # Stable sorting preserves insertion order on equal ranks. The sort key
    # is internal to this projection, not part of the forecast payload.
    rows.sort(key=lambda row: row.pop("order"))
    if throughput_stats is None:
        throughput_stats = tg_gate.media_gate.get_status().get("throughput", {})
    return compute_queue_runway(
        rows, throughput_stats=throughput_stats, history_entries=_bot.encode_history.get("records", []),
        window_cfg=getattr(_bot, "encode_window", None), now=sampled,
        overlap=bool(getattr(_bot, "pipeline_overlap", conf.PIPELINE_OVERLAP)),
    )


def render_queue_runway() -> str:
    result = current_queue_runway()
    window = getattr(_bot, "encode_window", None)
    hours = html_escape(f"{window['start']}–{window['end']}") if window else "Always open"
    rows = [
        f"• {h}h · {result[f'typical_{h}h']} typical / {result[f'pessimistic_{h}h']} pessimistic"
        for h in (12, 24, 48)
    ]
    share = result["bottleneck_share_pct"]
    limiting = "N/A" if share is None else f"{result['bottleneck_stage']} ({share}%)"
    return "\n".join([
        "<b>48-hour queue runway</b>", *rows, f"Window · {hours}",
        f"Limiting stage · {limiting}",
        f"Sample coverage · {result['sample_coverage']}",
    ])
