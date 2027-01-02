"""Implementation for dl prefetch."""

from . import dl_helpers as facade


class PrefetchManager:
    """Disk-budget-aware lookahead prefetch manager (CACHE_DL v2) keyed by queue_id.

    Stages prefetches into `downloads/.prefetch/{qid_hex}.{tok}.part` and atomically promotes
    verified downloads to `downloads/.prefetch/{qid_hex}.{tok}.ready` (or directly into `dl` when claimed),
    preserving up to `CACHE_DL_MAX_ITEMS` completed files across `/move` or `/sortq` reordering.
    """

    def __init__(self) -> None:
        self.ready: facade.OrderedDict[object, dict] = facade.OrderedDict()
        self.in_flight: dict[object, facade.asyncio.Task] = {}
        self.stage_paths: dict[object, str] = {}
        self.progress_by_qid: dict[object, tuple[int, int]] = {}
        # Only short receipt mutations and the atomic publication use this
        # lock. Never hold it while copying a large cross-volume input.
        self._ready_lock = facade.threading.RLock()
        self._promoting: dict[object, object] = {}

    @staticmethod
    def _qid_hex(target_qid, fallback: str = "") -> str:
        return facade.hashlib.sha1(str(target_qid if target_qid is not None else fallback).encode("utf-8", errors="ignore")).hexdigest()[:12]

    @classmethod
    def part_path(cls, dl: str, target_qid, run_token: str) -> str:
        base_dir = facade.os.path.dirname(facade.os.path.abspath(dl)) or facade.os.path.abspath("downloads")
        pref_dir = facade.os.path.join(base_dir, ".prefetch")
        qid_hex = cls._qid_hex(target_qid, dl)
        return facade.os.path.join(pref_dir, f"{qid_hex}.{run_token[:8]}.part")

    @classmethod
    def ready_path(cls, dl: str, target_qid, run_token: str | None = None) -> str:
        base_dir = facade.os.path.dirname(facade.os.path.abspath(dl)) or facade.os.path.abspath("downloads")
        pref_dir = facade.os.path.join(base_dir, ".prefetch")
        qid_hex = cls._qid_hex(target_qid, dl)
        suffix = f".{run_token[:8]}" if run_token else ""
        return facade.os.path.join(pref_dir, f"{qid_hex}{suffix}.ready")

    @staticmethod
    def max_items() -> int:
        val = getattr(facade._bot, "cache_dl_max_items", getattr(facade.conf, "CACHE_DL_MAX_ITEMS", 2))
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
        candidates = (path,) if path is not None else (facade.os.path.join("downloads", ".prefetch"), "downloads", ".")
        for candidate in candidates:
            try:
                free_bytes = int(facade.shutil.disk_usage(candidate).free)
                break
            except FileNotFoundError:
                continue
            except OSError:
                return 0
        else:
            return 0
        from bot.utils.disk_governor import minimum_free_gib

        min_free_gb = minimum_free_gib()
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
            entry = facade.os.stat(path, follow_symlinks=False)
        except (OSError, TypeError, ValueError):
            return None
        if not facade.stat.S_ISREG(entry.st_mode) or entry.st_size != size:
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
                entry = facade.os.stat(rp) if rp else None
            except OSError:
                entry = None
            if entry is None or not facade.stat.S_ISREG(entry.st_mode) or entry.st_size <= 0:
                with self._ready_lock:
                    if qid not in self._promoting and self.ready.get(qid) is info:
                        self.ready.pop(qid, None)
        for qid, t in list(self.in_flight.items()):
            if (t is None or t.done()) and self.in_flight.get(qid) is t:
                self.in_flight.pop(qid, None)

    def has_ready(self, qid, *, prune: bool = True) -> bool:
        if prune:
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
                "completed_at": facade.time.time(),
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
                    facade.s_remove(rp)
                facade.LOGS.debug(f"[PrefetchManager] Evicted oldest ready prefetch for qid={old_qid}")

    def evict_expired(self, *, active_qid=None, age=6 * 3600):
        """Evict only expired ready receipts that no foreground claim owns."""
        now = facade.time.time()
        removed = 0
        with self._ready_lock:
            for qid, info in list(self.ready.items()):
                if qid == active_qid or qid in self._promoting or qid in self.in_flight:
                    continue
                if now - info.get("completed_at", now) >= age:
                    self.ready.pop(qid)
                    path = info.get("ready_path")
                    if path:
                        facade.s_remove(path)
                        removed += 1
        return removed

    def find_qid_by_dl(self, target_dl: str):
        """Find a ready or in-flight prefetch queue_id whose target path matches `target_dl`."""
        self.prune_missing()
        if not target_dl:
            return None
        target_abs = facade.os.path.abspath(target_dl)
        for qid, info in self.ready_snapshot():
            dp = info.get("dl_path")
            if dp and facade.os.path.abspath(dp) == target_abs:
                return qid
        if (
            facade._cache_target_qid is not None
            and facade._cache_dl_path
            and facade.os.path.abspath(facade._cache_dl_path) == target_abs
            and (
                self.is_in_flight(facade._cache_target_qid)
                or (facade._cache_task is not None and not facade._cache_task.done())
            )
        ):
            return facade._cache_target_qid
        return None

    def get_in_flight(self, qid=None, target_dl: str | None = None):
        """Return `(matched_qid, task, stage_path)` if a prefetch is currently running for `qid` or `target_dl`."""
        self.prune_missing()
        if qid is not None:
            task = self.in_flight.get(qid)
            if task is not None and not task.done():
                return qid, task, self.stage_paths.get(qid)
            if (
                facade._cache_task is not None
                and not facade._cache_task.done()
                and facade._cache_target_qid == qid
            ):
                return qid, facade._cache_task, facade._cache_stage_path
        if target_dl:
            target_abs = facade.os.path.abspath(target_dl)
            if (
                facade._cache_task is not None
                and not facade._cache_task.done()
                and facade._cache_dl_path
                and facade.os.path.abspath(facade._cache_dl_path) == target_abs
            ):
                return facade._cache_target_qid, facade._cache_task, facade._cache_stage_path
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
        ready_dir = facade.os.path.dirname(facade.os.path.abspath(ready_path)) or "."
        try:
            ready_parent_stat = facade.os.stat(ready_dir)
        except OSError:
            return False
        if ready_parent_stat.st_dev != parent_stat.st_dev:
            return False
        o_tmpfile = getattr(facade.os, "O_TMPFILE", 0)
        if not o_tmpfile:
            return False
        fd = -1
        try:
            fd = facade.os.open(target_dir, o_tmpfile | facade.os.O_RDWR, 0o600)
            return facade.os.fstat(fd).st_dev == ready_stat.st_dev
        except OSError:
            return False
        finally:
            if fd >= 0:
                try:
                    facade.os.close(fd)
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
        if facade.os.path.abspath(original_target) != facade.os.path.abspath(target_dl):
            return 0
        try:
            target_dir = facade.os.path.dirname(facade.os.path.abspath(target_dl)) or "."
            ready_stat = facade.os.stat(ready_path)
            parent_stat = facade.os.stat(target_dir)
            if (
                facade.stat.S_ISREG(ready_stat.st_mode)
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
            return cls._file_identity(facade.os.lstat(path))
        except FileNotFoundError:
            return None

    @staticmethod
    def _promotion_stage(target):
        return facade.os.path.join(facade.os.path.dirname(facade.os.path.abspath(target)),
                            f".prefetch-promote-{facade.uuid.uuid4().hex}.part")

    @classmethod
    def _copy_ready_to_stage(cls, source, staged, source_stat, mark_created):
        """Create an isolated target-side copy without publishing it."""
        target_dir = facade.os.path.dirname(facade.os.path.abspath(staged)) or "."
        from bot.utils.disk_governor import minimum_free_gib

        min_free = minimum_free_gib()
        if facade.shutil.disk_usage(target_dir).free < source_stat.st_size + min_free * (1024 ** 3):
            raise OSError(facade.errno.ENOSPC, "Insufficient disk space to promote cached input across devices")
        fd = facade.os.open(staged, facade.os.O_CREAT | facade.os.O_EXCL | facade.os.O_WRONLY, 0o600)
        mark_created()
        facade.os.close(fd)
        facade.shutil.copy2(source, staged)
        after = facade.os.stat(source)
        if cls._file_identity(after) != cls._file_identity(source_stat) or facade.os.stat(staged).st_size != source_stat.st_size:
            raise OSError(facade.errno.EIO, "Cached prefetch changed during promotion")

    @staticmethod
    def _remove_stage(path):
        try:
            facade.os.unlink(path)
        except FileNotFoundError:
            pass
        except OSError as exc:
            facade.LOGS.warning(f"[PrefetchManager] Could not clean promotion staging file: {exc}")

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
                source_stat = facade.os.stat(rp) if rp else None
            except FileNotFoundError:
                source_stat = None
            if (source_stat is None or not facade.stat.S_ISREG(source_stat.st_mode)
                    or source_stat.st_size <= 0 or source_stat.st_size != info.get("size_bytes")):
                with self._ready_lock:
                    if self.ready.get(qid) is info:
                        self.ready.pop(qid, None)
                facade.LOGS.warning(f"[PrefetchManager] Cached file no longer matches its completed size for qid={qid}")
                return None

            facade.os.makedirs(facade.os.path.dirname(facade.os.path.abspath(target_dl)) or ".", exist_ok=True)
            target_identity = self._target_identity(target_dl)
            source_identity = self._file_identity(source_stat)
            with self._ready_lock:
                if not still_owned():
                    return None
                if self._file_identity(facade.os.stat(rp)) != source_identity or self._target_identity(target_dl) != target_identity:
                    raise OSError(facade.errno.EBUSY, "Cached promotion source or target changed")
                if not still_owned():
                    return None
                # Commit a same-device rename atomically; only EXDEV requires
                # the slow path. The receipt is removed only after success.
                try:
                    if facade.os.path.abspath(rp) != facade.os.path.abspath(target_dl):
                        facade.os.replace(rp, target_dl)
                except OSError as exc:
                    if exc.errno != facade.errno.EXDEV:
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
                if self._file_identity(facade.os.stat(rp)) != source_identity or self._target_identity(target_dl) != target_identity:
                    raise OSError(facade.errno.EBUSY, "Cached promotion source or target changed")
                if not still_owned():
                    return None
                facade.os.replace(staged, target_dl)
                self.ready.pop(qid, None)
                # Publication has already succeeded. A cache cleanup error
                # must not turn a verified target into a failed receipt.
                try:
                    facade.os.unlink(rp)
                except OSError as exc:
                    facade.LOGS.warning(f"[PrefetchManager] Could not clean promoted cache file: {exc}")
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

        cancelled = facade.threading.Event()
        staged = self._promotion_stage(target_dl)
        release = protect_temp_path(staged)
        worker = facade.asyncio.create_task(facade.asyncio.to_thread(
            self.claim_ready, qid, target_dl, cancelled=cancelled, staging_path=staged
        ))
        try:
            return await facade.asyncio.shield(worker)
        except facade.asyncio.CancelledError:
            # The worker must not publish if the caller cancels before the
            # atomic commit. A completed commit is already linearized.
            cancelled.set()
            completion = facade.asyncio.gather(worker, return_exceptions=True)
            while not completion.done():
                try:
                    await facade.asyncio.shield(completion)
                except facade.asyncio.CancelledError:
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
                        facade.s_remove(rp)
                        acted = True
                self.ready.clear()
            for qid, t in list(self.in_flight.items()):
                if t is not None and not t.done():
                    t.cancel()
                    acted = True
            self.in_flight.clear()
            self.stage_paths.clear()
            self.progress_by_qid.clear()
            return acted

        with self._ready_lock:
            info = self.ready.pop(target_qid, None)
            if info:
                rp = info.get("ready_path")
                if rp:
                    facade.s_remove(rp)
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
        from bot.utils.encode_ram_state import overlap_state

        if facade._prefetch_memory_holds or overlap_state() == "PRESSURE":
            return "foreground_memory_reservation"
        if pause_after_current or getattr(facade._bot, "pause_after_current", False):
            return "pause_after_current"
        if getattr(facade._bot, "shutting_down", False):
            return "shutting_down"
        if getattr(facade._bot, "draining", False):
            return "draining"
        if getattr(facade._bot, "paused", False):
            return "paused"
        try:
            from bot.utils.telemetry import read_container_memory

            limit = facade._effective_prefetch_max_ram_pct()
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
        eff_active = active_qid if active_qid is not None else getattr(facade.einfo, "queue_id", None)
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
                            facade.s_remove(rp)
                        evicted.append(qid)
        for qid in list(self.in_flight.keys()):
            if qid not in q_map:
                if facade.cancel_prefetch(target_qid=qid, preserve_ready=True):
                    cancelled.append(qid)
                self.in_flight.pop(qid, None)
                self.stage_paths.pop(qid, None)
                self.progress_by_qid.pop(qid, None)
        if facade._cache_target_qid is not None and facade._cache_target_qid not in q_map:
            if facade.cancel_prefetch(target_qid=facade._cache_target_qid, preserve_ready=True):
                if facade._cache_target_qid not in cancelled:
                    cancelled.append(facade._cache_target_qid)

        # Keep already-completed .ready items bounded to CACHE_DL_MAX_ITEMS.
        self._evict_excess()

        # 2. Suppress new prefetch and cancel non-active in-flight prefetch when paused/pressured.
        reason = self._suppress_prefetch_reason(pause_after_current=pause_after_current)
        if reason is not None:
            for qid in list(self.in_flight.keys()):
                if qid != eff_active:
                    if facade.cancel_prefetch(target_qid=qid, preserve_ready=True):
                        cancelled.append(qid)
                    self.progress_by_qid.pop(qid, None)
            if facade._cache_target_qid is not None and facade._cache_target_qid != eff_active:
                if facade.cancel_prefetch(target_qid=facade._cache_target_qid, preserve_ready=True):
                    if facade._cache_target_qid not in cancelled:
                        cancelled.append(facade._cache_target_qid)
            return {
                "evicted": evicted,
                "cancelled": cancelled,
                "scheduled": None,
                "suppressed": reason,
            }

        # 3. Identify the new immediate next eligible qid after reorders/edits.
        protected = get_protected_qids(q_map, include_slot_zero=False)
        if eff_active is not None:
            protected.add(eff_active)
        from bot.workers.auto.transcode_retry import get_next_processable_job

        new_next_qid, _ = get_next_processable_job(q_map, exclude_qids=protected)

        cap = self.max_items()
        in_flight_qids = list(self.in_flight.keys())
        if facade._cache_target_qid is not None and facade._cache_target_qid not in in_flight_qids:
            in_flight_qids.append(facade._cache_target_qid)
        for qid in in_flight_qids:
            if qid == eff_active or qid == new_next_qid:
                continue
            keep_nearly_done = (
                self.in_flight_progress(qid) > 0.85
                and (len(self.ready) + 1) <= cap
            )
            if not keep_nearly_done:
                if facade.cancel_prefetch(target_qid=qid, preserve_ready=True):
                    cancelled.append(qid)

        if (
            new_next_qid is not None
            and not self.has_ready(new_next_qid)
            and not self.is_in_flight(new_next_qid)
            and not (facade._cache_task is not None and not facade._cache_task.done() and facade._cache_target_qid == new_next_qid)
            and len(self.ready) < cap
            and bool(getattr(facade.conf, "CACHE_DL", False))
        ):
            scheduled = new_next_qid
            try:
                facade.asyncio.get_running_loop()
            except RuntimeError:
                pass
            else:
                facade.track_background_task(
                    facade.cache_dl(active_queue_id=eff_active),
                    name="prefetch:reconcile",
                )

        return {
            "evicted": evicted,
            "cancelled": cancelled,
            "scheduled": scheduled,
            "suppressed": None,
        }

    def cleanup_orphaned_staging_files(
        self, base_dir: str = "downloads", *, min_age=0, max_entries=None,
    ) -> tuple[int, int]:
        """Remove stale `.prefetch/` files not tracked in `ready` or active `stage_paths`."""
        from bot.utils.queue_utils import claim_unleased_path

        pref_dir = facade.os.path.join(facade.os.path.abspath(base_dir or "downloads"), ".prefetch")
        if (not facade.os.path.isdir(pref_dir) or facade.os.path.islink(pref_dir)
                or facade.os.path.islink(base_dir)):
            return 0, 0
        tracked: set[str] = set()
        for _, info in self.ready_snapshot():
            rp = info.get("ready_path") if isinstance(info, dict) else None
            if rp:
                tracked.add(facade.os.path.normcase(facade.os.path.realpath(rp)))
        for qid, task in tuple(self.in_flight.items()):
            if task is not None and not task.done():
                sp = self.stage_paths.get(qid)
                if sp:
                    tracked.add(facade.os.path.normcase(facade.os.path.realpath(sp)))
                    tracked.add(facade.os.path.normcase(facade.os.path.realpath(f"{sp}.temp")))
        removed = 0
        reclaimed = 0
        try:
            with facade.os.scandir(pref_dir) as it:
                for index, entry in enumerate(it):
                    if max_entries is not None and index >= max_entries:
                        break
                    try:
                        if entry.is_symlink():
                            continue
                        norm_p = facade.os.path.normcase(facade.os.path.realpath(entry.path))
                        if norm_p in tracked:
                            continue
                        if entry.is_file(follow_symlinks=False):
                            stat = entry.stat(follow_symlinks=False)
                            if min_age and facade.time.time() - stat.st_mtime < min_age:
                                continue
                            # Recheck publication and lease while removing the
                            # exact file observed by the janitor.
                            with self._ready_lock:
                                if any(
                                    isinstance(info, dict) and info.get("ready_path")
                                    and facade.os.path.normcase(facade.os.path.realpath(info["ready_path"])) == norm_p
                                    for info in self.ready.values()
                                ):
                                    continue
                                with claim_unleased_path(entry.path, stat) as acquired:
                                    if not acquired:
                                        continue
                                    facade.os.remove(entry.path)
                            removed += 1
                            reclaimed += stat.st_size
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


def reconcile_prefetch_with_queue(
    queue,
    *,
    active_qid=None,
    pause_after_current: bool = False,
) -> dict:
    """Module-level helper delegating to prefetch_manager.reconcile_prefetch_with_queue()."""
    return facade.prefetch_manager.reconcile_prefetch_with_queue(
        queue,
        active_qid=active_qid,
        pause_after_current=pause_after_current,
    )
