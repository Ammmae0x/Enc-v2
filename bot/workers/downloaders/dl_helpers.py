from bot.utils.file_io import file_io
import errno
import hashlib
import json
import shutil
import stat
import threading
import uuid
from collections import OrderedDict
from contextlib import asynccontextmanager

import aiofiles
from pyrogram import errors as pyro_errors

from bot import LOGS, asyncio, os, pyro, qb_lock, qbClient, queue_lock, time
from bot.config import _bot, conf
from bot.utils.bot_utils import (
    Qbit_c,
    get_aria2,
    get_queue,
    hbs,
    replace_proxy,
    sync_to_async,
    time_formatter,
    track_background_task,
)
from bot.utils.bot_utils import encode_info as einfo
from bot.utils.log_utils import log, logger
from bot.utils.os_utils import s_remove, safe_join_under
from bot.utils.queue_utils import resolve_source_msg_id
from bot.utils.tg_gate import normalize_parse_mode, tg_gate
from bot.utils.time_utils import format_eta_value
from bot.utils.ui_utils import render_transfer_card
from bot.web.progress import TransferSlot, display_basename, finish_transfer, transfer

_cache_task: asyncio.Task | None = None
_cache_dl_path: str | None = None
_cache_spawning: bool = False
_prefetch_memory_holds: int = 0
_cache_stage_path: str | None = None
_cache_target_qid = None
_self_cached_qid = None
_cache_run_token: str | None = None
_cache_progress_slot: TransferSlot | None = None
_cache_dashboard_binding: tuple[asyncio.Task, TransferSlot, int | None] | None = None
_last_dl_heartbeat_seq: int = 0
_prefetch_heartbeats: dict[object, int] = {}
_last_progress_edit: float = 0.0
_progress_editing: bool = False
_last_message_edits: dict = {}
_MAX_LAST_EDIT_ENTRIES: int = 500
_editing_messages: set = set()


class PrefetchManager:
    """Disk-budget-aware lookahead prefetch manager (CACHE_DL v2) keyed by queue_id.

    Stages prefetches into `downloads/.prefetch/{qid_hex}.{tok}.part` and atomically promotes
    verified downloads to `downloads/.prefetch/{qid_hex}.{tok}.ready` (or directly into `dl` when claimed),
    preserving up to `CACHE_DL_MAX_ITEMS` completed files across `/move` or `/sortq` reordering.
    """

    def __init__(self) -> None:
        self.ready: OrderedDict[object, dict] = OrderedDict()
        self.in_flight: dict[object, asyncio.Task] = {}
        self.stage_paths: dict[object, str] = {}
        self.progress_by_qid: dict[object, tuple[int, int]] = {}
        # Only short receipt mutations and the atomic publication use this
        # lock. Never hold it while copying a large cross-volume input.
        self._ready_lock = threading.RLock()
        self._promoting: dict[object, object] = {}

    @staticmethod
    def _qid_hex(target_qid, fallback: str = "") -> str:
        return hashlib.sha1(str(target_qid if target_qid is not None else fallback).encode("utf-8", errors="ignore")).hexdigest()[:12]

    @classmethod
    def part_path(cls, dl: str, target_qid, run_token: str) -> str:
        base_dir = os.path.dirname(os.path.abspath(dl)) or os.path.abspath("downloads")
        pref_dir = os.path.join(base_dir, ".prefetch")
        qid_hex = cls._qid_hex(target_qid, dl)
        return os.path.join(pref_dir, f"{qid_hex}.{run_token[:8]}.part")

    @classmethod
    def ready_path(cls, dl: str, target_qid, run_token: str | None = None) -> str:
        base_dir = os.path.dirname(os.path.abspath(dl)) or os.path.abspath("downloads")
        pref_dir = os.path.join(base_dir, ".prefetch")
        qid_hex = cls._qid_hex(target_qid, dl)
        suffix = f".{run_token[:8]}" if run_token else ""
        return os.path.join(pref_dir, f"{qid_hex}{suffix}.ready")

    @staticmethod
    def max_items() -> int:
        val = getattr(_bot, "cache_dl_max_items", getattr(conf, "CACHE_DL_MAX_ITEMS", 2))
        try:
            return max(1, min(5, int(val or 2)))
        except (TypeError, ValueError):
            return 2

    @staticmethod
    def compute_usable_budget_bytes(active_est_output_bytes: int = 0, path: str | None = None) -> int:
        """Compute the usable budget on the filesystem receiving prefetch bytes."""
        # Downloads may be a separate writable volume from the app's working
        # directory. Only fall back to an existing parent for a not-yet-created
        # default cache directory; permission or I/O errors must fail closed.
        candidates = (path,) if path is not None else (os.path.join("downloads", ".prefetch"), "downloads", ".")
        for candidate in candidates:
            try:
                free_bytes = int(shutil.disk_usage(candidate).free)
                break
            except FileNotFoundError:
                continue
            except OSError:
                return 0
        else:
            return 0
        min_free_gb = float(getattr(conf, "DISK_MIN_FREE_GB", 2.0) or 0.0)
        reserve = int((min_free_gb + 2.0) * (1024 ** 3))
        return max(0, free_bytes - reserve - max(0, int(active_est_output_bytes or 0)))

    def has_disk_budget(
        self,
        est_file_bytes: int = 0,
        *,
        active_est_output_bytes: int = 0,
        path: str | None = None,
    ) -> bool:
        usable = self.compute_usable_budget_bytes(
            active_est_output_bytes=active_est_output_bytes, path=path
        )
        need = int(est_file_bytes) if (est_file_bytes and est_file_bytes > 0) else (512 * 1024 * 1024)
        return usable >= need

    def ready_snapshot(self):
        with self._ready_lock:
            return list(self.ready.items())

    def _verified_ready_file(self, qid, info):
        if not isinstance(info, dict):
            return None
        size = info.get("size_bytes")
        path = info.get("ready_path")
        if type(size) is not int or size <= 0 or not path:
            return None
        try:
            entry = os.stat(path, follow_symlinks=False)
        except (OSError, TypeError, ValueError):
            return None
        if not stat.S_ISREG(entry.st_mode) or entry.st_size != size:
            return None
        # A claim/discard can change the receipt during the filesystem read.
        with self._ready_lock:
            if self.ready.get(qid) is info and qid not in self._promoting:
                return path, self._file_identity(entry), info
        return None

    def dashboard_ready_file(self, qid):
        """Read the exact ready receipt and file identity, without claiming it."""
        with self._ready_lock:
            info = self.ready.get(qid) if qid not in self._promoting else None
        return self._verified_ready_file(qid, info)

    def dashboard_ready_sizes(self):
        """Read verified, unclaimed cached sizes without pruning or publishing files."""
        with self._ready_lock:
            candidates = [(qid, info) for qid, info in self.ready.items() if qid not in self._promoting]
        sizes = {}
        for qid, info in candidates:
            verified = self._verified_ready_file(qid, info)
            if verified is not None:
                sizes[qid] = verified[1][2]
        return sizes

    def prune_missing(self) -> None:
        for qid, info in self.ready_snapshot():
            rp = info.get("ready_path")
            try:
                entry = os.stat(rp) if rp else None
            except OSError:
                entry = None
            if entry is None or not stat.S_ISREG(entry.st_mode) or entry.st_size <= 0:
                with self._ready_lock:
                    if qid not in self._promoting and self.ready.get(qid) is info:
                        self.ready.pop(qid, None)
        for qid, t in list(self.in_flight.items()):
            if (t is None or t.done()) and self.in_flight.get(qid) is t:
                self.in_flight.pop(qid, None)

    def has_ready(self, qid) -> bool:
        self.prune_missing()
        with self._ready_lock:
            return qid in self.ready

    def is_in_flight(self, qid) -> bool:
        t = self.in_flight.get(qid)
        return bool(t is not None and not t.done())

    def has_any_in_flight(self) -> bool:
        self.prune_missing()
        return bool(self.in_flight)

    def register_ready(self, qid, ready_p: str, dl_p: str, size_bytes: int) -> None:
        with self._ready_lock:
            self.ready[qid] = {
                "ready_path": ready_p,
                "dl_path": dl_p,
                "size_bytes": int(size_bytes),
                "completed_at": time.time(),
            }
            self.ready.move_to_end(qid)
            self._evict_excess()

    def _evict_excess(self) -> None:
        with self._ready_lock:
            cap = self.max_items()
            while len(self.ready) > cap:
                # A foreground claim pins its receipt, not a potentially
                # unrelated oldest queue entry or a partial destination.
                missing = object()
                old_qid = next((qid for qid in self.ready if qid not in self._promoting), missing)
                if old_qid is missing:
                    break
                info = self.ready.pop(old_qid)
                rp = info.get("ready_path")
                if rp:
                    s_remove(rp)
                LOGS.debug(f"[PrefetchManager] Evicted oldest ready prefetch for qid={old_qid}")

    def find_qid_by_dl(self, target_dl: str):
        """Find a ready or in-flight prefetch queue_id whose target path matches `target_dl`."""
        self.prune_missing()
        if not target_dl:
            return None
        target_abs = os.path.abspath(target_dl)
        for qid, info in self.ready_snapshot():
            dp = info.get("dl_path")
            if dp and os.path.abspath(dp) == target_abs:
                return qid
        if (
            _cache_target_qid is not None
            and _cache_dl_path
            and os.path.abspath(_cache_dl_path) == target_abs
            and (
                self.is_in_flight(_cache_target_qid)
                or (_cache_task is not None and not _cache_task.done())
            )
        ):
            return _cache_target_qid
        return None

    def get_in_flight(self, qid=None, target_dl: str | None = None):
        """Return `(matched_qid, task, stage_path)` if a prefetch is currently running for `qid` or `target_dl`."""
        self.prune_missing()
        if qid is not None:
            task = self.in_flight.get(qid)
            if task is not None and not task.done():
                return qid, task, self.stage_paths.get(qid)
            if (
                _cache_task is not None
                and not _cache_task.done()
                and _cache_target_qid == qid
            ):
                return qid, _cache_task, _cache_stage_path
        if target_dl:
            target_abs = os.path.abspath(target_dl)
            if (
                _cache_task is not None
                and not _cache_task.done()
                and _cache_dl_path
                and os.path.abspath(_cache_dl_path) == target_abs
            ):
                return _cache_target_qid, _cache_task, _cache_stage_path
        return qid, None, None

    @staticmethod
    def _same_atomic_rename_device(
        ready_path: str,
        target_dir: str,
        ready_stat,
        parent_stat,
    ) -> bool:
        """Verify atomic rename compatibility across standard filesystems and Linux OverlayFS.

        On OverlayFS, directory `st_dev` can differ from regular-file `st_dev` even on the
        exact same mount. Verify parent directory devices first, then probe the regular-file
        `st_dev` in `target_dir` via an unnamed `O_TMPFILE` fd (zero directory entries written).
        """
        if ready_stat.st_dev == parent_stat.st_dev:
            return True
        ready_dir = os.path.dirname(os.path.abspath(ready_path)) or "."
        try:
            ready_parent_stat = os.stat(ready_dir)
        except OSError:
            return False
        if ready_parent_stat.st_dev != parent_stat.st_dev:
            return False
        o_tmpfile = getattr(os, "O_TMPFILE", 0)
        if not o_tmpfile:
            return False
        fd = -1
        try:
            fd = os.open(target_dir, o_tmpfile | os.O_RDWR, 0o600)
            return os.fstat(fd).st_dev == ready_stat.st_dev
        except OSError:
            return False
        finally:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass

    def reusable_ready_bytes(self, qid, target_dl: str, expected_size: int) -> int:
        """Credit only a complete exact cache entry that can be renamed in-place.

        This is a read-only estimate. The foreground must reserve the full
        input again if the ready entry disappears before it starts a download.
        """
        if expected_size <= 0 or not target_dl:
            return 0
        with self._ready_lock:
            info = self.ready.get(qid)
        if not info or info.get("size_bytes") != expected_size:
            return 0
        ready_path, original_target = info.get("ready_path"), info.get("dl_path")
        if not ready_path or not original_target:
            return 0
        if os.path.abspath(original_target) != os.path.abspath(target_dl):
            return 0
        try:
            target_dir = os.path.dirname(os.path.abspath(target_dl)) or "."
            ready_stat = os.stat(ready_path)
            parent_stat = os.stat(target_dir)
            if (
                stat.S_ISREG(ready_stat.st_mode)
                and ready_stat.st_size == expected_size
                and self._same_atomic_rename_device(
                    ready_path, target_dir, ready_stat, parent_stat
                )
            ):
                with self._ready_lock:
                    if self.ready.get(qid) is info:
                        return expected_size
        except OSError:
            pass
        return 0

    @staticmethod
    def _file_identity(entry):
        return (entry.st_dev, entry.st_ino, entry.st_size, entry.st_mtime_ns, entry.st_ctime_ns)

    @classmethod
    def _target_identity(cls, path):
        try:
            return cls._file_identity(os.lstat(path))
        except FileNotFoundError:
            return None

    @staticmethod
    def _promotion_stage(target):
        return os.path.join(os.path.dirname(os.path.abspath(target)),
                            f".prefetch-promote-{uuid.uuid4().hex}.part")

    @classmethod
    def _copy_ready_to_stage(cls, source, staged, source_stat, mark_created):
        """Create an isolated target-side copy without publishing it."""
        target_dir = os.path.dirname(os.path.abspath(staged)) or "."
        min_free = max(0.0, float(getattr(conf, "DISK_MIN_FREE_GB", 2.0) or 0.0))
        if shutil.disk_usage(target_dir).free < source_stat.st_size + min_free * (1024 ** 3):
            raise OSError(errno.ENOSPC, "Insufficient disk space to promote cached input across devices")
        fd = os.open(staged, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        mark_created()
        os.close(fd)
        shutil.copy2(source, staged)
        after = os.stat(source)
        if cls._file_identity(after) != cls._file_identity(source_stat) or os.stat(staged).st_size != source_stat.st_size:
            raise OSError(errno.EIO, "Cached prefetch changed during promotion")

    @staticmethod
    def _remove_stage(path):
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
        except OSError as exc:
            LOGS.warning(f"[PrefetchManager] Could not clean promotion staging file: {exc}")

    def claim_ready(self, qid, target_dl: str, *, cancelled=None, staging_path=None) -> str | None:
        """Claim one exact completed receipt, with a short locked atomic commit.

        Async callers run this operation in a worker. The potentially large
        copy never holds the receipt lock, so normal queue controls, cache
        replacement and discard can proceed during that copy.
        """
        if qid is None and target_dl:
            qid = self.find_qid_by_dl(target_dl)
        if qid is None:
            return None
        token = object()
        with self._ready_lock:
            if qid in self._promoting or (cancelled is not None and cancelled.is_set()):
                return None
            info = self.ready.get(qid)
            if not info:
                return None
            self._promoting[qid] = token
        rp = info.get("ready_path")
        staged = staging_path or self._promotion_stage(target_dl)
        stage_created = False

        def still_owned():
            # Called only with the lock held, immediately before publication.
            return (self._promoting.get(qid) is token and self.ready.get(qid) is info
                    and (cancelled is None or not cancelled.is_set()))

        def mark_created():
            nonlocal stage_created
            stage_created = True

        try:
            try:
                source_stat = os.stat(rp) if rp else None
            except FileNotFoundError:
                source_stat = None
            if (source_stat is None or not stat.S_ISREG(source_stat.st_mode)
                    or source_stat.st_size <= 0 or source_stat.st_size != info.get("size_bytes")):
                with self._ready_lock:
                    if self.ready.get(qid) is info:
                        self.ready.pop(qid, None)
                LOGS.warning(f"[PrefetchManager] Cached file no longer matches its completed size for qid={qid}")
                return None

            os.makedirs(os.path.dirname(os.path.abspath(target_dl)) or ".", exist_ok=True)
            target_identity = self._target_identity(target_dl)
            source_identity = self._file_identity(source_stat)
            with self._ready_lock:
                if not still_owned():
                    return None
                if self._file_identity(os.stat(rp)) != source_identity or self._target_identity(target_dl) != target_identity:
                    raise OSError(errno.EBUSY, "Cached promotion source or target changed")
                if not still_owned():
                    return None
                # Commit a same-device rename atomically; only EXDEV requires
                # the slow path. The receipt is removed only after success.
                try:
                    if os.path.abspath(rp) != os.path.abspath(target_dl):
                        os.replace(rp, target_dl)
                except OSError as exc:
                    if exc.errno != errno.EXDEV:
                        raise
                else:
                    self.ready.pop(qid, None)
                    return target_dl

            # No lock across the actual copy. Set the staging ownership
            # marker only after the exclusive create has succeeded.
            if cancelled is not None and cancelled.is_set():
                return None
            self._copy_ready_to_stage(rp, staged, source_stat, mark_created)
            with self._ready_lock:
                if not still_owned():
                    return None
                if self._file_identity(os.stat(rp)) != source_identity or self._target_identity(target_dl) != target_identity:
                    raise OSError(errno.EBUSY, "Cached promotion source or target changed")
                if not still_owned():
                    return None
                os.replace(staged, target_dl)
                self.ready.pop(qid, None)
                # Publication has already succeeded. A cache cleanup error
                # must not turn a verified target into a failed receipt.
                try:
                    os.unlink(rp)
                except OSError as exc:
                    LOGS.warning(f"[PrefetchManager] Could not clean promoted cache file: {exc}")
                return target_dl
        finally:
            if stage_created:
                self._remove_stage(staged)
            with self._ready_lock:
                if self._promoting.get(qid) is token:
                    self._promoting.pop(qid, None)

    async def claim_ready_async(self, qid, target_dl):
        """Keep the Telegram loop free and drain the worker on cancellation."""
        from bot.utils.queue_utils import protect_temp_path

        cancelled = threading.Event()
        staged = self._promotion_stage(target_dl)
        release = protect_temp_path(staged)
        worker = asyncio.create_task(asyncio.to_thread(
            self.claim_ready, qid, target_dl, cancelled=cancelled, staging_path=staged
        ))
        try:
            return await asyncio.shield(worker)
        except asyncio.CancelledError:
            # The worker must not publish if the caller cancels before the
            # atomic commit. A completed commit is already linearized.
            cancelled.set()
            completion = asyncio.gather(worker, return_exceptions=True)
            while not completion.done():
                try:
                    await asyncio.shield(completion)
                except asyncio.CancelledError:
                    continue
            raise
        finally:
            release()

    def discard(self, target_qid=None, *, force: bool = False) -> bool:
        acted = False
        if force or target_qid is None:
            with self._ready_lock:
                for _, info in list(self.ready.items()):
                    rp = info.get("ready_path")
                    if rp:
                        s_remove(rp)
                        acted = True
                self.ready.clear()
            for qid, t in list(self.in_flight.items()):
                if t is not None and not t.done():
                    t.cancel()
                    acted = True
            self.in_flight.clear()
            self.stage_paths.clear()
            return acted

        with self._ready_lock:
            info = self.ready.pop(target_qid, None)
            if info:
                rp = info.get("ready_path")
                if rp:
                    s_remove(rp)
                acted = True
        t = self.in_flight.pop(target_qid, None)
        if t is not None and not t.done():
            t.cancel()
            acted = True
        self.stage_paths.pop(target_qid, None)
        self.progress_by_qid.pop(target_qid, None)
        return acted

    def record_progress(self, qid, current: int, total: int) -> None:
        if qid is None:
            return
        try:
            cur_i = int(current or 0)
            tot_i = int(total or 0)
        except (TypeError, ValueError):
            return
        if tot_i > 0 and cur_i >= 0:
            self.progress_by_qid[qid] = (min(cur_i, tot_i), tot_i)

    def in_flight_progress(self, qid) -> float:
        entry = self.progress_by_qid.get(qid)
        if not entry:
            return 0.0
        cur_i, tot_i = entry
        if tot_i <= 0:
            return 0.0
        return max(0.0, min(1.0, float(cur_i) / float(tot_i)))

    def _suppress_prefetch_reason(self, *, pause_after_current: bool = False) -> str | None:
        from bot.utils.encode_ram_governor import overlap_state

        if _prefetch_memory_holds or overlap_state() == "PRESSURE":
            return "foreground_memory_reservation"
        if pause_after_current or getattr(_bot, "pause_after_current", False):
            return "pause_after_current"
        if getattr(_bot, "shutting_down", False):
            return "shutting_down"
        if getattr(_bot, "draining", False):
            return "draining"
        if getattr(_bot, "paused", False):
            return "paused"
        try:
            from bot.utils.telemetry import read_container_memory

            limit = _effective_prefetch_max_ram_pct()
            try:
                mem = read_container_memory(cache_ttl_s=0.5)
            except TypeError:
                mem = read_container_memory()
            pct = float(mem.get("pressure_pct", mem.get("pct", 0.0)) or 0.0)
            if limit > 0 and pct >= limit:
                return "high_ram"
        except (OSError, ValueError, TypeError, KeyError, RuntimeError):
            pass
        if not self.has_disk_budget(0):
            return "low_disk"
        return None

    def reconcile_prefetch_with_queue(
        self,
        queue,
        *,
        active_qid=None,
        pause_after_current: bool = False,
    ) -> dict:
        """Reconcile cached/in-flight prefetch state with queue edits, reorders, and pause/resource limits."""
        from bot.utils.queue_utils import get_protected_qids

        q_map = queue if isinstance(queue, dict) else {}
        eff_active = active_qid if active_qid is not None else getattr(einfo, "queue_id", None)
        evicted: list = []
        cancelled: list = []
        scheduled = None

        # 1. Immediately evict/cancel any prefetch whose qid is no longer in queue.
        for qid, info in list(self.ready_snapshot()):
            if qid not in q_map:
                with self._ready_lock:
                    if qid not in self._promoting and self.ready.get(qid) is info:
                        self.ready.pop(qid, None)
                        rp = info.get("ready_path") if isinstance(info, dict) else None
                        if rp:
                            s_remove(rp)
                        evicted.append(qid)
        for qid in list(self.in_flight.keys()):
            if qid not in q_map:
                if cancel_prefetch(target_qid=qid, preserve_ready=True):
                    cancelled.append(qid)
                self.in_flight.pop(qid, None)
                self.stage_paths.pop(qid, None)
                self.progress_by_qid.pop(qid, None)
        if _cache_target_qid is not None and _cache_target_qid not in q_map:
            if cancel_prefetch(target_qid=_cache_target_qid, preserve_ready=True):
                if _cache_target_qid not in cancelled:
                    cancelled.append(_cache_target_qid)

        # Keep already-completed .ready items bounded to CACHE_DL_MAX_ITEMS.
        self._evict_excess()

        # 2. Suppress new prefetch and cancel non-active in-flight prefetch when paused/pressured.
        reason = self._suppress_prefetch_reason(pause_after_current=pause_after_current)
        if reason is not None:
            for qid in list(self.in_flight.keys()):
                if qid != eff_active:
                    if cancel_prefetch(target_qid=qid, preserve_ready=True):
                        cancelled.append(qid)
                    self.progress_by_qid.pop(qid, None)
            if _cache_target_qid is not None and _cache_target_qid != eff_active:
                if cancel_prefetch(target_qid=_cache_target_qid, preserve_ready=True):
                    if _cache_target_qid not in cancelled:
                        cancelled.append(_cache_target_qid)
            return {
                "evicted": evicted,
                "cancelled": cancelled,
                "scheduled": None,
                "suppressed": reason,
            }

        # 3. Identify the new immediate next pending qid after reorders/edits.
        protected = get_protected_qids(q_map, include_slot_zero=False)
        if eff_active is not None:
            protected.add(eff_active)
        new_next_qid = next((qid for qid in q_map if qid not in protected), None)

        cap = self.max_items()
        in_flight_qids = list(self.in_flight.keys())
        if _cache_target_qid is not None and _cache_target_qid not in in_flight_qids:
            in_flight_qids.append(_cache_target_qid)
        for qid in in_flight_qids:
            if qid == eff_active or qid == new_next_qid:
                continue
            keep_nearly_done = (
                self.in_flight_progress(qid) > 0.85
                and (len(self.ready) + 1) <= cap
            )
            if not keep_nearly_done:
                if cancel_prefetch(target_qid=qid, preserve_ready=True):
                    cancelled.append(qid)

        if (
            new_next_qid is not None
            and not self.has_ready(new_next_qid)
            and not self.is_in_flight(new_next_qid)
            and not (_cache_task is not None and not _cache_task.done() and _cache_target_qid == new_next_qid)
            and len(self.ready) < cap
            and bool(getattr(conf, "CACHE_DL", False))
        ):
            scheduled = new_next_qid
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                pass
            else:
                track_background_task(
                    cache_dl(active_queue_id=eff_active),
                    name="prefetch:reconcile",
                )

        return {
            "evicted": evicted,
            "cancelled": cancelled,
            "scheduled": scheduled,
            "suppressed": None,
        }

    def cleanup_orphaned_staging_files(self, base_dir: str = "downloads") -> tuple[int, int]:
        """Remove stale `.prefetch/` files not tracked in `ready` or active `stage_paths`."""
        pref_dir = os.path.join(os.path.abspath(base_dir or "downloads"), ".prefetch")
        if not os.path.isdir(pref_dir):
            return 0, 0
        tracked: set[str] = set()
        for _, info in self.ready_snapshot():
            rp = info.get("ready_path") if isinstance(info, dict) else None
            if rp:
                tracked.add(os.path.normcase(os.path.realpath(rp)))
        for qid, task in self.in_flight.items():
            if task is not None and not task.done():
                sp = self.stage_paths.get(qid)
                if sp:
                    tracked.add(os.path.normcase(os.path.realpath(sp)))
                    tracked.add(os.path.normcase(os.path.realpath(f"{sp}.temp")))
        removed = 0
        reclaimed = 0
        try:
            with os.scandir(pref_dir) as it:
                for entry in it:
                    try:
                        if entry.is_symlink():
                            continue
                        norm_p = os.path.normcase(os.path.realpath(entry.path))
                        if norm_p in tracked:
                            continue
                        if entry.is_file(follow_symlinks=False):
                            sz = int(entry.stat(follow_symlinks=False).st_size)
                            os.remove(entry.path)
                            removed += 1
                            reclaimed += sz
                    except FileNotFoundError:
                        continue
                    except OSError:
                        continue
        except OSError:
            pass
        return removed, reclaimed

    def get_status(self) -> dict:
        self.prune_missing()
        ready = self.ready_snapshot()
        return {
            "ready_count": len(ready),
            "ready_qids": [qid for qid, _ in ready],
            "ready_bytes": sum(int(v.get("size_bytes") or 0) for _, v in ready),
            "in_flight_count": len(self.in_flight),
            "max_items": self.max_items(),
            "usable_budget_bytes": self.compute_usable_budget_bytes(),
        }


prefetch_manager = PrefetchManager()


def reconcile_prefetch_with_queue(
    queue,
    *,
    active_qid=None,
    pause_after_current: bool = False,
) -> dict:
    """Module-level helper delegating to prefetch_manager.reconcile_prefetch_with_queue()."""
    return prefetch_manager.reconcile_prefetch_with_queue(
        queue,
        active_qid=active_qid,
        pause_after_current=pause_after_current,
    )


def clean_aria_dl(download):
    aria2 = get_aria2()
    download.remove(force=True, files=True)
    if download.following_id:
        download = aria2.get_download(download.following_id)
        download.remove(force=True, files=True)


def rm_leech_file(*gids):
    for gid in gids:
        try:
            if not gid:
                continue
            aria2 = get_aria2()
            download = aria2.get_download(gid)
            download.remove(force=True, files=True)
            if download.followed_by_ids:
                download = aria2.get_download(download.followed_by_ids[0])
                download.remove(force=True, files=True)
        except Exception as _exc:
            log(_exc)


def get_qbclient(temp=False):
    if qbClient is None:
        raise RuntimeError("qbittorrent-api is not installed in this environment.")
    port = conf.QBIT_PORT if not temp else conf.QBIT_PORT2
    return qbClient(
        host="localhost",
        port=port,
        VERIFY_WEBUI_CERTIFICATE=False,
        REQUESTS_ARGS={"timeout": (30, 60)},
    )


async def rm_torrent_file(*hashes, qb=None):
    if not qb:
        qb = await sync_to_async(get_qbclient)
    for hash in hashes:
        try:
            await sync_to_async(
                qb.torrents_delete, delete_files=True, torrent_hashes=hash
            )
        except Exception as _exc:
            log(_exc)


async def rm_torrent_tag(*tags, qb=None):
    if not qb:
        qb = await sync_to_async(get_qbclient)
    for tag in tags:
        try:
            await sync_to_async(qb.torrents_delete_tags, tags=tag)
        except Exception as _exc:
            log(_exc)


async def get_files_from_torrent(hash, tag=None, qb=None):
    # qb.login()
    qb = await sync_to_async(get_qbclient) if not qb else qb
    torrent = await sync_to_async(qb.torrents_info, torrent_hashes=hash, tag=tag)
    if not torrent:
        return []
    files = torrent[0].files
    file_list = [file["name"] for file in files]
    return file_list


def _effective_prefetch_max_ram_pct() -> float:
    from bot.config import _bot
    from bot.utils.telemetry import is_low_ram_container

    raw = getattr(_bot, "prefetch_max_ram_pct", None)
    if raw is None:
        return 70.0 if is_low_ram_container() else 80.0
    try:
        return float(raw)
    except (TypeError, ValueError):
        return 70.0 if is_low_ram_container() else 80.0


async def _wait_prefetch_memory(current):
    from bot.config import _bot
    from bot.utils.telemetry import read_container_memory
    from bot.workers.encoders.encode import get_all_active_encoders

    from bot.utils.encode_ram_governor import overlap_state

    while current() and not getattr(_bot, "shutting_down", False):
        if overlap_state() == "PRESSURE":
            await asyncio.sleep(2.5)
            continue
        limit = _effective_prefetch_max_ram_pct()
        if not limit or not get_all_active_encoders():
            return True
        try:
            memory = read_container_memory(cache_ttl_s=0.5)
            if memory.get("pressure_pct", memory["pct"]) < limit:
                return True
        except (OSError, ValueError, TypeError, KeyError, RuntimeError):
            return True
        await asyncio.sleep(5)
    return False


def _prefetch_stage_path(dl: str, target_qid, run_token: str) -> str:
    """Build an isolated staging path under `<dl_dir>/.prefetch/` that never collides with foreground `.temp`."""
    return PrefetchManager.part_path(dl, target_qid, run_token)


def dashboard_ready_sizes():
    return prefetch_manager.dashboard_ready_sizes()


def dashboard_ready_file(qid):
    return prefetch_manager.dashboard_ready_file(qid)


def dashboard_prefetch_context():
    """Return only the active lookahead task's own telemetry and known size."""
    binding = _cache_dashboard_binding
    if binding is None:
        return None
    task, slot, expected = binding
    if task is not _cache_task or slot is not _cache_progress_slot or task.done() or slot.closed:
        return None
    return slot, expected


def cancel_prefetch(target_qid=None, *, force: bool = False, preserve_ready: bool = False) -> bool:
    """Cancel an in-flight background prefetch task and remove orphaned cached artifacts.

    When `target_qid` is provided (and `force` is False), cancellation/cleanup only
    applies if the active/ready prefetch belongs to that queue item, leaving multi-pass
    self-cache (`_self_cached_qid`) untouched unless `force=True` or `target_qid == _self_cached_qid`.
    When `preserve_ready=True`, completed `.ready` items remain cached across queue reorders (`/move`, `/sortq`).
    """
    global _cache_task, _cache_dl_path, _cache_stage_path, _cache_target_qid, _cache_run_token, _cache_progress_slot, _self_cached_qid, _cache_dashboard_binding
    if force or (target_qid is not None and _self_cached_qid == target_qid):
        _self_cached_qid = None

    acted = False
    if not preserve_ready:
        if prefetch_manager.discard(target_qid=target_qid, force=force):
            acted = True

    matches = force or target_qid is None or _cache_target_qid == target_qid
    if not matches:
        return acted

    _cache_run_token = None
    finish_transfer("prefetch", _cache_progress_slot)
    _cache_progress_slot = None
    _cache_dashboard_binding = None
    task_running = _cache_task is not None and not _cache_task.done()
    if task_running:
        # A supervisor may already have cancelled the worker. Let it finish
        # removing its own staging file rather than interrupting that cleanup.
        if not _cache_task.cancelling():
            _cache_task.cancel()
        acted = True
    dl_path = _cache_dl_path
    stage_path = _cache_stage_path
    # Only unlink synchronously when the background task is already finished/absent;
    # an in-flight task cleans up its own isolated staging path inside media_download_slot.
    if not task_running:
        if stage_path:
            s_remove(stage_path, f"{stage_path}.temp")
            acted = True
        if dl_path and not preserve_ready and (force or target_qid is not None or _cache_target_qid is not None):
            s_remove(dl_path, f"{dl_path}.temp")
            acted = True
    _cache_task = None
    _cache_target_qid = None
    _cache_dl_path = None
    _cache_stage_path = None
    if _self_cached_qid is None and not prefetch_manager.ready:
        _bot.cached = False
    return acted


@asynccontextmanager
async def hold_background_prefetch(active_qid):
    """Reserve RAM for an explicit low-memory foreground operation.

    Preserve completed cache entries and never cancel the foreground item's
    own transfer. An already-running lookahead must finish its cancellation
    cleanup before the optional operation starts.
    """
    global _prefetch_memory_holds
    _prefetch_memory_holds += 1
    try:
        task, qid = _cache_task, _cache_target_qid
        if task is not None and not task.done():
            if qid is None or qid == active_qid:
                raise RuntimeError("Background transfer ownership is not safely separable")
            cancel_prefetch(target_qid=qid, preserve_ready=True)
            done, _ = await asyncio.wait({task}, timeout=5.0)
            if not done:
                raise RuntimeError("Background prefetch cleanup still in progress")
            LOGS.info("[autosub] Background prefetch drained before transcription.")
        yield
    finally:
        _prefetch_memory_holds -= 1


def clear_self_cache(target_qid=None) -> None:
    """Clear current job's multi-pass self-cache flag without clobbering another job's prefetch."""
    global _self_cached_qid
    if target_qid is None or _self_cached_qid == target_qid:
        _self_cached_qid = None
        if (
            _cache_target_qid is None
            and not (_cache_task is not None and not _cache_task.done())
            and not prefetch_manager.ready
        ):
            _bot.cached = False


def record_download_heartbeat(target_qid=None, stage_path: str | None = None) -> int:
    """Update monotonic download progress heartbeat for stall detection when .temp is pre-truncated."""
    global _last_dl_heartbeat_seq
    _last_dl_heartbeat_seq += 1
    seq = _last_dl_heartbeat_seq
    if target_qid is not None:
        _prefetch_heartbeats[target_qid] = seq
    if stage_path:
        _prefetch_heartbeats[stage_path] = seq
    return seq


def get_download_heartbeat(target_qid=None, stage_path: str | None = None) -> int:
    """Return latest monotonic download heartbeat sequence for the given prefetch or global download."""
    specific = 0
    found_specific = False
    if target_qid is not None and target_qid in _prefetch_heartbeats:
        specific = max(specific, _prefetch_heartbeats[target_qid])
        found_specific = True
    if stage_path and stage_path in _prefetch_heartbeats:
        specific = max(specific, _prefetch_heartbeats[stage_path])
        found_specific = True
    if found_specific:
        return specific
    return _last_dl_heartbeat_seq


async def _prefetch_progress_cb(current, total, target_qid=None, stage_path=None, slot=None, display_name=None):
    if slot is not None and slot.closed:
        return
    prefetch_manager.record_progress(target_qid, current, total)
    transfer("prefetch", stage_path or _cache_dl_path, current, total,
             **({"slot": slot} if slot is not None else {}),
             **({"display_name": display_name} if display_name is not None else {}))
    record_download_heartbeat(target_qid=target_qid, stage_path=stage_path)


async def download2(
    dl,
    file,
    message=None,
    e=None,
    target_qid=None,
    *,
    stage_as_ready: bool = False,
    cascade_active_qid=None,
    cascade_est_out: int = 0,
    expected_bytes: int = 0,
):
    global _cache_task, _cache_dl_path, _cache_stage_path, _cache_target_qid, _cache_run_token, _cache_progress_slot, _cache_dashboard_binding
    if (
        _prefetch_memory_holds
        or getattr(_bot, "draining", False)
        or getattr(_bot, "pause_after_current", False)
        or "maintenance" in _bot.paused
    ):
        return
    run_token = uuid.uuid4().hex
    dashboard_slot = TransferSlot()
    dashboard_name = str(dl)
    dashboard_slot.display_name = display_basename(dashboard_name)
    known_bytes = expected_bytes if type(expected_bytes) is int and expected_bytes > 0 else None
    dashboard_slot.expected_bytes = known_bytes
    stage_path = _prefetch_stage_path(dl, target_qid, run_token)
    isolated_ready = stage_as_ready and target_qid is not None
    ready_target = PrefetchManager.ready_path(dl, target_qid, run_token) if isolated_ready else dl
    try:
        await file_io(os.makedirs, os.path.dirname(stage_path), exist_ok=True)
    except OSError:
        # Never fall back to a foreground download path.
        return None
    if _prefetch_memory_holds:
        return None
    try:
        async def _run_download(my_token: str, my_stage: str, my_ready: str):
            global _cache_task, _cache_dl_path, _cache_stage_path, _cache_target_qid, _cache_run_token, _cache_progress_slot, _cache_dashboard_binding
            max_attempts = 2
            curr_attempt = 1
            should_cascade = False
            completed = False
            stage_cleaned = False
            try:
                res = None
                dl_t0 = time.monotonic()
                dl_snap = tg_gate.media_gate.snapshot_aimd_counters()
                while curr_attempt <= max_attempts:
                    try:
                        if not await _wait_prefetch_memory(lambda: _cache_run_token == my_token and _cache_target_qid == target_qid):
                            return
                        async with tg_gate.media_download_slot(
                            is_prefetch=True,
                            cancel_prefetch_cb=lambda qid=target_qid: cancel_prefetch(target_qid=qid, preserve_ready=True),
                        ):
                            try:
                                dl_t0 = time.monotonic()
                                dl_snap = tg_gate.media_gate.snapshot_aimd_counters()
                                record_download_heartbeat(target_qid=target_qid, stage_path=my_stage)
                                if not message:
                                    res = await pyro.download_media(
                                        message=file,
                                        file_name=my_stage,
                                        progress=_prefetch_progress_cb,
                                        progress_args=(target_qid, my_stage, dashboard_slot, dashboard_name),
                                    )
                                else:
                                    ttt = time.time()
                                    media_type = str(message.media)
                                    if media_type == "MessageMediaType.DOCUMENT":
                                        media_mssg = "Downloading a file…"
                                    else:
                                        media_mssg = "Downloading a video…"
                                    res = await pyro.download_media(
                                        message=message,
                                        file_name=my_stage,
                                        progress=progress_for_pyrogram,
                                        progress_args=(pyro, media_mssg, e, ttt, target_qid, my_stage, dashboard_slot, dashboard_name),
                                    )
                            except asyncio.CancelledError:
                                # Clean our isolated staging file BEFORE releasing _dl_semaphore
                                paths = [my_stage, f"{my_stage}.temp"]
                                if not tg_gate.media_gate.has_foreground_download():
                                    paths.append(f"{dl}.temp")
                                await file_io(s_remove, *paths)
                                stage_cleaned = True
                                if _cache_run_token == my_token and not prefetch_manager.ready:
                                    _bot.cached = False
                                raise
                        break
                    except pyro_errors.FloodWait as fw_err:
                        wait_sec = float(getattr(fw_err, "value", 1) or 1)
                        await tg_gate.record_flood_wait(wait_sec, method="download_media")
                        if wait_sec > 30.0 or curr_attempt >= max_attempts:
                            raise
                        await asyncio.sleep(wait_sec + 1.0)
                        curr_attempt += 1
                        continue
                dl_elapsed = time.monotonic() - dl_t0
                actual_path = res or my_stage
                if (
                    _cache_run_token == my_token
                    and actual_path
                    and await file_io(os.path.isfile, actual_path)
                ):
                    fsize = await file_io(os.path.getsize, actual_path)
                    # A path returned by the downloader alone is not proof
                    # of completion. When Telegram provided a current exact
                    # size, never advertise mismatched bytes as a ready hit.
                    if expected_bytes > 0 and fsize != expected_bytes:
                        LOGS.warning(
                            f"[PrefetchManager] Incomplete prefetch for qid={target_qid}: "
                            f"expected {expected_bytes} bytes, got {fsize}."
                        )
                        fsize = 0
                    needs_move = os.path.abspath(actual_path) != os.path.abspath(my_ready)
                    if fsize > 0 and needs_move:
                        await file_io(os.makedirs, os.path.dirname(os.path.abspath(my_ready)) or ".", exist_ok=True)
                    if fsize > 0 and _cache_run_token == my_token:
                        final_path = my_ready if needs_move else actual_path
                        if needs_move:
                            await file_io(os.replace, actual_path, final_path)
                        if _cache_run_token != my_token:
                            # A replacement may have started during the move.
                            # Only the old run's isolated path belongs to us.
                            if isolated_ready:
                                await file_io(s_remove, my_ready)
                            return None
                        try:
                            from bot.utils.file_io import advise_clean_file_cache

                            await file_io(advise_clean_file_cache, final_path)
                        except Exception:
                            pass
                        if isolated_ready:
                            prefetch_manager.register_ready(target_qid, final_path, dl, fsize)
                            should_cascade = (
                                bool(getattr(conf, "CACHE_DL", False))
                                and len(prefetch_manager.ready) < prefetch_manager.max_items()
                            )
                        _bot.cached = True
                        completed = True
                        tg_gate.media_gate.log_download_complete(
                            os.path.basename(dl),
                            fsize,
                            dl_elapsed,
                            dl_snap,
                        )
                        return final_path
                if _cache_run_token == my_token and not prefetch_manager.ready:
                    _bot.cached = False
                await file_io(s_remove, my_stage, f"{my_stage}.temp")
                return None
            except asyncio.CancelledError:
                if _cache_run_token == my_token and not prefetch_manager.ready:
                    _bot.cached = False
                cleanup = [] if stage_cleaned else [my_stage, f"{my_stage}.temp"]
                if isolated_ready and not completed:
                    # file_io waits for the rename's thread before propagating
                    # cancellation, so this cannot race that same writer.
                    cleanup.append(my_ready)
                if cleanup:
                    await file_io(s_remove, *cleanup)
                raise
            except Exception as exc:
                if _cache_run_token == my_token and not prefetch_manager.ready:
                    _bot.cached = False
                cleanup = [my_stage, f"{my_stage}.temp"]
                if isolated_ready and not completed:
                    cleanup.append(my_ready)
                await file_io(s_remove, *cleanup)
                await logger(exc)
                return None
            finally:
                finish_transfer("prefetch", dashboard_slot, keep_complete=completed)
                if target_qid is not None:
                    tracked_task = prefetch_manager.in_flight.get(target_qid)
                    tracked_stage = prefetch_manager.stage_paths.get(target_qid)
                    # Cancellation cleanup may finish after the same queue
                    # item has already started a new prefetch.
                    if (
                        (tracked_task is None or tracked_task is asyncio.current_task())
                        and tracked_stage in (None, my_stage)
                    ):
                        prefetch_manager.in_flight.pop(target_qid, None)
                        prefetch_manager.stage_paths.pop(target_qid, None)
                        prefetch_manager.progress_by_qid.pop(target_qid, None)
                        _prefetch_heartbeats.pop(target_qid, None)
                if my_stage:
                    _prefetch_heartbeats.pop(my_stage, None)
                if _cache_run_token == my_token:
                    _cache_task = None
                    _cache_target_qid = None
                    _cache_dl_path = None
                    _cache_stage_path = None
                    _cache_run_token = None
                    _cache_progress_slot = None
                    _cache_dashboard_binding = None
                if (
                    should_cascade
                    and not getattr(_bot, "shutting_down", False)
                    and bool(getattr(conf, "CACHE_DL", False))
                    and len(prefetch_manager.ready) < prefetch_manager.max_items()
                ):
                    async def _cascade_next_prefetch():
                        await asyncio.sleep(0)
                        await cache_dl(
                            active_queue_id=cascade_active_qid,
                            active_est_output_bytes=cascade_est_out,
                        )

                    track_background_task(_cascade_next_prefetch(), name="prefetch:cascade")

        _cache_target_qid = target_qid
        _cache_dl_path = dl
        _cache_stage_path = stage_path
        _cache_run_token = run_token
        _cache_progress_slot = dashboard_slot
        _cache_task = track_background_task(
            _run_download(run_token, stage_path, ready_target),
            name=f"prefetch:{target_qid}",
        )
        _cache_dashboard_binding = (_cache_task, dashboard_slot, known_bytes)
        if target_qid is not None:
            prefetch_manager.in_flight[target_qid] = _cache_task
            prefetch_manager.stage_paths[target_qid] = stage_path
        return _cache_task
    except Exception as exc:
        if _cache_run_token == run_token:
            if not prefetch_manager.ready:
                _bot.cached = False
            _cache_target_qid = None
            _cache_dl_path = None
            _cache_stage_path = None
            _cache_run_token = None
            _cache_progress_slot = None
            _cache_dashboard_binding = None
        finish_transfer("prefetch", dashboard_slot)
        await file_io(s_remove, stage_path, f"{stage_path}.temp")
        await logger(exc)
        return None


async def get_leech_name(url):
    aria2 = get_aria2()
    dinfo = Qbit_c()
    download = None
    downloads = None
    try:
        url = replace_proxy(url)
        downloads = await sync_to_async(aria2.add, url, {"dir": f"{os.getcwd()}/temp"})
        download = downloads[0] if downloads else None
        c_time = time.time()
        while True:
            download = await sync_to_async(aria2.get_download, downloads[0].gid)
            download = download.live
            if download.followed_by_ids:
                gid = download.followed_by_ids[0]
                download = await sync_to_async(aria2.get_download, gid)
            if time.time() - c_time > 300:
                dinfo.error = "E408: Getting filename timed out."
                break
            if download.status == "error":
                dinfo.error = "E" + download.error_code + ": " + download.error_message
                break
            if download.name.startswith("[METADATA]") or download.name.endswith(
                ".torrent"
            ):
                await asyncio.sleep(1)
                continue
            if not download.total_length and (
                not (ext := os.path.splitext(download.name)[1]) or "?" in ext
            ):
                await asyncio.sleep(1)
                continue
            if not download.bittorrent:
                file_path = str(download.files[0].path.absolute())
                dir_path = str(download.dir.absolute())
                if not file_path.startswith(dir_path):
                    await asyncio.sleep(1)
                    continue

            dinfo.name = download.name
            break
    except asyncio.CancelledError:
        raise
    except Exception as e:
        dinfo.error = e
        await logger(e)
    finally:
        target_dl = download or (downloads[0] if downloads else None)
        if target_dl is not None:
            try:
                await sync_to_async(clean_aria_dl, target_dl)
            except Exception:
                pass
    return dinfo


async def base_get_torrent(url):
    qinfo = Qbit_c()
    tag = "qb_dl" + str(uuid.uuid4())
    url = replace_proxy(url)
    qb = None
    q_hash = None
    try:
        qb = await sync_to_async(get_qbclient, True)
        op = await sync_to_async(
            qb.torrents_add,
            url,
            save_path=os.getcwd() + "/temp",
            seeding_time_limit=0,
            is_paused=False,
            tags=tag,
        )
        st = time.time()
        if op.lower() == "ok.":
            tor_info = await sync_to_async(qb.torrents_info, tag=tag)
            if len(tor_info) == 0:
                while True:
                    tor_info = await sync_to_async(qb.torrents_info, tag=tag)
                    if len(tor_info) > 0:
                        break
                    elif time.time() - st >= conf.QBIT_TIMEOUT:
                        qinfo.error = "Failed to add torrent…"
                        return qinfo
                    await asyncio.sleep(1)
        else:
            qinfo.error = "This Torrent already added or unsupported/invalid link/file"
            return qinfo
        q_hash = tor_info[0].hash
        if tor_info[0].state == "metaDL":
            st = time.time()
            while True:
                tor_info = await sync_to_async(qb.torrents.info, tag=tag)
                if not tor_info:
                    qinfo.error = "Torrent disappeared while getting metadata…"
                    return qinfo
                q_hash = tor_info[0].hash
                if tor_info[0].state != "metaDL":
                    break
                elif time.time() - st >= 360:
                    qinfo.error = "Failed to get metadata…"
                    return qinfo
                await asyncio.sleep(1)
        if tor_info[0].state == "error":
            qinfo.error = "An unknown error occurred."
            return qinfo
        qinfo.hash = tor_info[0].hash
        q_hash = qinfo.hash
        await sync_to_async(qb.torrents_pause, torrent_hashes=qinfo.hash)
        qinfo.file_list = await get_files_from_torrent(qinfo.hash, tag, qb)
        qinfo.count = len(qinfo.file_list)
        name = (os.path.split(qinfo.file_list[0]))[1] if qinfo.count == 1 else None
        qinfo.name = name or tor_info[0].name
    except asyncio.CancelledError:
        raise
    except Exception as e:
        qinfo.error = e
        await logger(e)
    finally:
        if q_hash and qb is not None:
            try:
                await rm_torrent_file(q_hash, qb=qb)
            except Exception:
                pass
        if qb is not None:
            try:
                await rm_torrent_tag(tag, qb=qb)
            except Exception:
                pass
    return qinfo


async def get_torrent(url):
    async with qb_lock:
        return await base_get_torrent(url)


def _next_prefetch_target(active_id):
    """Select the first currently eligible Telegram job with the queue locked."""
    queue = get_queue()
    items = list(queue.items())
    try:
        from bot.workers.auto.pipeline import upload_pipeline

        in_flight_uploads = upload_pipeline.in_flight_qids
    except Exception:
        in_flight_uploads = frozenset()
    if active_id is not None and active_id in queue:
        candidates = items
    else:
        candidates = items[1:]
    meta_map = getattr(_bot, "queue_meta", None) or {}
    from bot.workers.auto.transcode import retry_deadlines, retry_eligible_at

    deadlines = retry_deadlines()
    now = time.time()
    for k, val in candidates:
        if k == active_id or k in in_flight_uploads or retry_eligible_at(k, deadlines) > now:
            continue
        if prefetch_manager.has_ready(k) or prefetch_manager.is_in_flight(k):
            continue
        try:
            c_uri = val[2][4][1]
        except (IndexError, KeyError, TypeError):
            c_uri = None
        if not c_uri:
            c_meta = meta_map.get(k) if isinstance(meta_map.get(k), dict) else {}
            return (k, val), int(c_meta.get("size_bytes") or 0)
    return None, 0


async def cache_dl(check=False, cached=False, active_queue_id=None, *, active_est_output_bytes: int = 0):
    global _self_cached_qid, _cache_spawning
    prefetch_manager.prune_missing()
    if check:
        has_self = bool(
            _bot.cached and (active_queue_id is None or _self_cached_qid == active_queue_id)
        )
        has_ready = bool(
            active_queue_id is not None and prefetch_manager.has_ready(active_queue_id)
        )
        running_prefetch = _cache_task is not None and not _cache_task.done()
        legacy_target_cached = bool(
            _bot.cached
            and not prefetch_manager.ready
            and _self_cached_qid is None
        )
        has_prefetch = bool(
            (running_prefetch or legacy_target_cached)
            and (active_queue_id is None or _cache_target_qid == active_queue_id)
        )
        return bool(has_self or has_ready or has_prefetch)
    if cached:
        _self_cached_qid = active_queue_id
        _bot.cached = True
        return
    from bot.utils.encode_ram_governor import overlap_state

    if overlap_state() == "PRESSURE" or _prefetch_memory_holds or _cache_spawning or (_cache_task is not None and not _cache_task.done()):
        return
    if len(prefetch_manager.ready) >= prefetch_manager.max_items():
        return
    _cache_spawning = True
    try:
        active_id = active_queue_id or getattr(einfo, "queue_id", None)
        async with queue_lock:
            target_pair, est_size_bytes = _next_prefetch_target(active_id)
            if not target_pair:
                return
            chat_id, msg_id = target_pair[0]
            filename, u_msg, v = target_pair[1]

        if not prefetch_manager.has_disk_budget(
            est_size_bytes, active_est_output_bytes=active_est_output_bytes
        ):
            LOGS.info(
                f"[PrefetchManager] Skipping prefetch for qid={target_pair[0]}: insufficient disk budget "
                f"(usable={hbs(prefetch_manager.compute_usable_budget_bytes(active_est_output_bytes=active_est_output_bytes)) or '0 B'})"
            )
            return

        dl = safe_join_under("downloads", filename)
        user, msg = u_msg
        if not msg:
            source_msg_id = resolve_source_msg_id(msg_id)
            if source_msg_id is None:
                return
            msg = await tg_gate.execute(
                pyro.get_messages,
                chat_id,
                source_msg_id,
                max_retries=2,
                max_wait=5.0,
                raise_on_flood=False,
            )
        else:
            msg._client = pyro
        if not msg or getattr(msg, "empty", False) or getattr(msg, "text", None):
            return
        media = getattr(msg, "video", None) or getattr(msg, "document", None)
        if not media:
            return
        file = media.file_id
        # Queue metadata is only an early estimate. Always prefer the current
        # resolved Telegram size when it is known and recheck the budget after
        # the lookup, even for an unknown size (which uses the default reserve).
        raw_size = getattr(media, "file_size", None)
        try:
            resolved_size = int(raw_size) if raw_size is not None and not isinstance(raw_size, bool) else 0
        except (TypeError, ValueError, OverflowError):
            resolved_size = 0
        if resolved_size > 0:
            est_size_bytes = resolved_size
        if not prefetch_manager.has_disk_budget(
            est_size_bytes, active_est_output_bytes=active_est_output_bytes
        ):
            size_label = hbs(est_size_bytes) if est_size_bytes > 0 else "unknown size"
            LOGS.info(
                f"[PrefetchManager] Skipping prefetch for {filename}: {size_label} exceeds disk budget."
            )
            return
        # Telegram message resolution may have taken several seconds. Recheck
        # the actual next eligible job, not just its old queue ID; unrelated
        # appends are fine but removal/reprioritization must stop stale caching.
        async with queue_lock:
            if (
                _prefetch_memory_holds
                or getattr(_bot, "draining", False)
                or getattr(_bot, "pause_after_current", False)
                or getattr(_bot, "shutting_down", False)
                or "maintenance" in _bot.paused
            ):
                return
            current_active = getattr(einfo, "queue_id", None) or active_id
            current_pair, _ = _next_prefetch_target(current_active)
            if not current_pair or current_pair[0] != target_pair[0] or current_pair[1][0] != filename:
                return
            if not prefetch_manager.ready:
                _bot.cached = False
            # Publish the in-flight task before queue mutations can cancel it.
            # download2 only prepares its staging directory and schedules the
            # background download; it does not wait for Telegram under this lock.
            await download2(
                dl,
                file,
                target_qid=target_pair[0],
                stage_as_ready=True,
                cascade_active_qid=current_active,
                cascade_est_out=active_est_output_bytes,
                expected_bytes=max(0, resolved_size),
            )
    except Exception as exc:
        await logger(exc)
        if not prefetch_manager.ready:
            _bot.cached = False
    finally:
        _cache_spawning = False


async def progress_for_pyrogram(current, total, bot, ud_type, message, start,
                                target_qid=None, stage_path=None, slot=None, display_name=None):
    if slot is not None and slot.closed:
        return
    if slot is None:
        target_qid, stage_path = _cache_target_qid, _cache_stage_path
    prefetch_manager.record_progress(target_qid, current, total)
    transfer("prefetch", stage_path or _cache_dl_path, current, total, start=start,
             **({"slot": slot} if slot is not None else {}),
             **({"display_name": display_name} if display_name is not None else {}))
    global _last_progress_edit, _progress_editing
    record_download_heartbeat(target_qid, stage_path)
    if not message or tg_gate.is_flooded():
        return
    now = time.time()
    diff = now - start
    msg_key = id(message)
    last_edit = _last_message_edits.get(msg_key, 0.0)
    is_editing = msg_key in _editing_messages or _progress_editing

    interval = float(getattr(conf, "PROGRESS_UPDATE_INTERVAL", 30.0))
    if len(_last_message_edits) > _MAX_LAST_EDIT_ENTRIES:
        stale_cutoff = now - max(interval * 10.0, 600.0)
        for k in [k for k, ts in _last_message_edits.items() if ts < stale_cutoff]:
            _last_message_edits.pop(k, None)
        while len(_last_message_edits) >= _MAX_LAST_EDIT_ENTRIES:
            oldest_k = min(_last_message_edits, key=_last_message_edits.get)
            _last_message_edits.pop(oldest_k, None)
    if (now - last_edit >= interval or current == total) and not is_editing:
        _editing_messages.add(msg_key)
        _progress_editing = True
        _last_message_edits[msg_key] = now
        _last_progress_edit = now
        try:
            percentage = (current * 100 / total) if total > 0 else 0
            status = "downloads" + "/status.json"
            if await file_io(os.path.exists, status):
                try:
                    async with aiofiles.open(status, mode="r") as f:
                        statusMsg = json.loads(await f.read())
                    if not statusMsg.get("running", True):
                        bot.stop_transmission()
                except Exception:
                    pass
            speed = current / diff if diff > 0 else 0
            remaining_bytes = max(0, total - current)
            eta_sec = (
                int(remaining_bytes / speed)
                if (speed > 0 and total > current)
                else (0 if total > 0 and current >= total else None)
            )
            base_eta, eta_clock = format_eta_value(eta_sec)
            card_text = render_transfer_card(
                title=f"⬇️ {str(ud_type or 'Downloading…').strip().strip('`*')}",
                pct=percentage if total > 0 else None,
                current_str=hbs(current),
                total_str=hbs(total),
                speed_str=hbs(speed),
                eta_base=base_eta,
                eta_clock=eta_clock,
                elapsed_str=time_formatter(diff),
            )
            try:
                if not message.photo:
                    await tg_gate.execute(
                        message.edit_text,
                        text=card_text,
                        parse_mode=normalize_parse_mode("html", is_pyrogram=True),
                        disable_web_page_preview=True,
                        max_wait=0.0 if current != total else 3.0,
                        raise_on_flood=False,
                        max_retries=1,
                        priority=tg_gate.PRIORITY_P3_PROGRESS if current != total else tg_gate.PRIORITY_P1_IMPORTANT,
                    )
                else:
                    await tg_gate.execute(
                        message.edit_caption,
                        caption=card_text,
                        parse_mode=normalize_parse_mode("html", is_pyrogram=True),
                        max_wait=0.0 if current != total else 3.0,
                        raise_on_flood=False,
                        max_retries=1,
                        priority=tg_gate.PRIORITY_P3_PROGRESS if current != total else tg_gate.PRIORITY_P1_IMPORTANT,
                    )
            except (pyro_errors.FloodWait, getattr(pyro_errors, "FloodPremiumWait", pyro_errors.FloodWait)) as e:
                wait_val = float(getattr(e, "value", 1) or 1)
                msg_chat = getattr(getattr(message, "chat", None), "id", None)
                if not isinstance(msg_chat, int):
                    raw_cid = getattr(message, "chat_id", None)
                    msg_chat = raw_cid if isinstance(raw_cid, int) else None
                raw_mid = getattr(message, "id", None)
                msg_mid = raw_mid if isinstance(raw_mid, int) else None
                await tg_gate.record_flood_wait(
                    wait_val,
                    method="edit",
                    chat_id=msg_chat,
                    msg_id=msg_mid,
                )
            except Exception:
                pass
        finally:
            _editing_messages.discard(msg_key)
            _progress_editing = False
            if current == total:
                _last_message_edits.pop(msg_key, None)
