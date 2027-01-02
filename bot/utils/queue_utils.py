import hashlib
import math
import os
from collections import Counter, OrderedDict
from collections.abc import Iterable
from contextlib import asynccontextmanager, contextmanager
from threading import RLock
from typing import Any

from bot import LOGS, _LoopBoundLock, asyncio, batch_lock, conf, pyro, queue_lock
from bot.config import _bot

from .callback_protocol import extract_callback_identity, safe_callback_answer
from .file_io import file_io
from .history_utils import compute_speed_averages, estimate_job_seconds
from .log_utils import logger
from .msg_utils import user_is_allowed, user_is_owner
from .tg_gate import tg_gate
from .time_utils import (
    _format_stdr,
    format_finish_clock,
    project_finish_clock_with_window,
)
from .ui_utils import html_escape, ui_button, utf16_len

STATUS_START = 1
PAGES = 1
PAGE_NO = 1
STATUS_LIMIT = 10
_queue_status_lock = _LoopBoundLock()

# Immutable compact token registry for Queue Manager callbacks (<= 64 bytes, immune to index shift)
_QM_KEY_TO_TOK: "OrderedDict[Any, str]" = OrderedDict()
_QM_TOK_TO_KEY: "OrderedDict[str, Any]" = OrderedDict()
_QM_TOKEN_CAP = 4096


def resolve_source_msg_id(msg_id: Any) -> int | None:
    """Resolve canonical integer Telegram message ID from an int or `force_dup` composite ID."""
    if isinstance(msg_id, int) and not isinstance(msg_id, bool):
        return msg_id if msg_id > 0 else None
    if isinstance(msg_id, str):
        raw = msg_id.strip().split("_", 1)[0]
        if raw.isdigit():
            val = int(raw)
            return val if val > 0 else None
    return None


QUEUE_SAVE_ERROR = "Failed to persist queue changes. Queue unchanged."

RETRY_SETTLEMENT_WARNING = (
    "Retry queue entry preserved; failure-record rollback unconfirmed. "
    "Queue acquisition paused. Check storage health before resuming."
)


class RetrySettlementUnconfirmed(RuntimeError):
    """A durable retry insertion must remain until its old receipt is safe."""


def preserve_retry_after_unconfirmed_rollback():
    """Keep the durable insertion and pause acquisition for reconciliation."""
    from bot.workers.auto import transcode
    from bot.workers.handlers.queue import sync_active_queue_uids

    if not transcode.entime.ind_pause:
        transcode.entime.pause_indefinitely()
    sync_active_queue_uids()
    bump_queue_version()
    LOGS.warning("[failed_jobs] Owner action required: %s", RETRY_SETTLEMENT_WARNING)


@asynccontextmanager
async def report_cancelled_queue_save(notify):
    """Place outside the queue locks so a slow Telegram reply cannot stall writers."""
    try:
        yield
    except asyncio.CancelledError as exc:
        if getattr(exc, "outcome", "failed") == "failed":
            try:
                await notify()
            except Exception:
                LOGS.warning("Could not report cancelled queue save", exc_info=True)
        raise


class QueueSnapshot:
    """Rollback for locked mutations that replace, reorder or remove entries.

    Copy the mappings, retaining live Telegram objects. Callers must replace
    changed entries instead of editing nested values in place.
    """

    def __init__(self, *, batches=False, deleting=False):
        self.queue = _bot.queue.copy()
        self.meta = _bot.queue_meta.copy()
        self.snapshots = [(_bot.queue, self.queue), (_bot.queue_meta, self.meta)]
        self.batches = _bot.batch_queue.copy() if batches or deleting else {}
        if batches or deleting:
            self.snapshots.append((_bot.batch_queue, self.batches))
        if deleting:
            from bot.workers.auto import transcode

            for mapping in (_bot.job_map_overrides, transcode._job_attempts):
                self.snapshots.append((mapping, mapping.copy()))

    def restore(self):
        for mapping, previous in self.snapshots:
            mapping.clear()
            mapping.update(previous)
        bump_queue_version()

    async def persist_retry(self, save, retried_ids):
        """Commit retry insertion and failed-job retirement under queue and config locks."""
        from bot.utils.backup_utils import change_config_locked
        from bot.workers.auto.transcode import persist_failed_jobs

        if not await self.persist(save):
            return False
        previous = list(_bot.failed_jobs)
        _bot.failed_jobs[:] = [item for item in previous if id(item) not in retried_ids]
        try:
            await change_config_locked("failed_jobs", persist_failed_jobs)
        except BaseException as exc:
            _bot.failed_jobs[:] = previous
            if getattr(exc, "config_rollback_unconfirmed", False):
                preserve_retry_after_unconfirmed_rollback()
                if not isinstance(exc, Exception):
                    raise
                raise RetrySettlementUnconfirmed(RETRY_SETTLEMENT_WARNING) from exc
            self.restore()
            if await save() is False:
                raise RuntimeError("Could not persist retry rollback") from exc
            if not isinstance(exc, Exception):
                raise
            return False
        return True

    async def persist(self, save, *, finalize_removals=True):
        return await _persist_queue_change(
            save, self.restore, self.publish_removals if finalize_removals else None
        )

    def record_removals(self):
        """Publish durable removal IDs synchronously before optional file I/O."""
        from .queue_query import record_completed_qid

        removed = self.queue.keys() - _bot.queue.keys()
        for key in removed:
            record_completed_qid(key)
        return removed

    async def discard_removed_subtitles(self, removed):
        from .web_subs import discard

        metas = [meta for key in removed
                 if isinstance((meta := self.meta.get(key)), dict) and meta.get("web_subtitle")]
        if metas:
            def discard_all():
                for meta in metas:
                    discard(meta)

            try:
                # Keep queue ownership until the last unlink has settled. A
                # legacy restore can otherwise adopt the still-existing path.
                await file_io(discard_all)
            except Exception:
                # Subtitle cleanup is best effort after durable retirement.
                # A failed executor must not make a committed deletion look
                # like a failed save or cause the encoder to retry it.
                LOGS.warning("Could not finish optional subtitle cleanup", exc_info=True)

    async def publish_removals(self):
        """Publish irreversible removal effects once all stores have committed."""
        await self.discard_removed_subtitles(self.record_removals())


async def _persist_queue_change(save, restore, publish_removals=None):
    """Share settlement rules across full and metadata-only rollback scopes."""
    try:
        saved = await save() is not False
    except asyncio.CancelledError as exc:
        outcome = getattr(exc, "outcome", "failed")
        if outcome == "failed":
            restore()
        elif outcome == "committed" and publish_removals is not None:
            await publish_removals()
        raise
    except Exception as exc:
        if getattr(exc, "outcome", None) == "unknown":
            raise
        LOGS.exception("Queue persistence failed")
        saved = False
    if saved:
        if publish_removals is not None:
            await publish_removals()
        return True
    restore()
    return False


async def persist_queue_metadata_locked(qid, updated, save):
    """Replace one metadata row under queue_lock without copying other jobs."""
    metadata = _bot.queue_meta
    had_row = qid in metadata
    previous = metadata.get(qid)
    metadata[qid] = updated

    def restore():
        if had_row:
            metadata[qid] = previous
        else:
            metadata.pop(qid, None)
        bump_queue_version()

    # No queue entries were removed; don't scan the entire queue to publish
    # removals. The writer still captures its full durable snapshot.
    return await _persist_queue_change(save, restore)


def bump_queue_version() -> int:
    """Increment the monotonic queue mutation counter used by /status (O(1) change detection)."""
    ver = int(getattr(_bot, "queue_version", 0)) + 1
    _bot.queue_version = ver
    return ver


def register_qm_key(key: Any) -> str:
    """Return a compact, underscore-free immutable token (`k<8hex>`) for queue key `key`."""
    existing = _QM_KEY_TO_TOK.get(key)
    if existing and _QM_TOK_TO_KEY.get(existing) == key:
        _QM_KEY_TO_TOK.move_to_end(key)
        _QM_TOK_TO_KEY.move_to_end(existing)
        return existing
    base = "k" + hashlib.blake2s(repr(key).encode("utf-8"), digest_size=4).hexdigest()
    tok = base
    suffix = 0
    while tok in _QM_TOK_TO_KEY and _QM_TOK_TO_KEY[tok] != key:
        suffix += 1
        tok = f"{base}{suffix:x}"
    _QM_KEY_TO_TOK[key] = tok
    _QM_TOK_TO_KEY[tok] = key
    while len(_QM_TOK_TO_KEY) > _QM_TOKEN_CAP:
        old_tok, old_key = _QM_TOK_TO_KEY.popitem(last=False)
        if _QM_KEY_TO_TOK.get(old_key) == old_tok:
            _QM_KEY_TO_TOK.pop(old_key, None)
    return tok


def _in_flight_upload_qids() -> frozenset[Any]:
    try:
        from bot.workers.auto.pipeline import upload_pipeline

        return upload_pipeline.in_flight_qids
    except Exception:
        return frozenset()


def _delivery_eta_qids() -> frozenset[Any]:
    """Already-encoded work in either inline or overlapping delivery."""
    from bot.workers.auto import job_control

    return frozenset(_in_flight_upload_qids()) | job_control.delivery_qids()


def is_any_stage_active() -> bool:
    """Return True when Stage 2 (`ejob.busy` / active encoder) or Stage 3 (`upload_pipeline.is_active`) is running."""
    try:
        from bot.utils.bot_utils import encode_job as ejob

        if getattr(ejob, "busy", False):
            return True
    except Exception:
        pass
    try:
        from bot.workers.encoders.encode import get_all_active_encoders

        if get_all_active_encoders():
            return True
    except Exception:
        pass
    try:
        from bot.workers.auto.pipeline import upload_pipeline

        if upload_pipeline.is_active:
            return True
    except Exception:
        pass
    return False


def get_protected_qids(
    queue: dict[Any, Any] | None = None,
    *,
    include_slot_zero: bool = False,
) -> set[Any]:
    """Return queue IDs currently owned by Stage 2 (`einfo.queue_id`) or Stage 3 (`upload_pipeline.in_flight_qids`).

    Also includes slot 0 of `queue` when `include_slot_zero=True` or `is_any_stage_active()` is True.
    """
    protected: set[Any] = set()
    try:
        from bot.utils.bot_utils import encode_info as einfo

        active_id = getattr(einfo, "queue_id", None)
        if active_id is not None:
            protected.add(active_id)
    except Exception:
        pass
    protected.update(_in_flight_upload_qids())
    q_map = queue if queue is not None else getattr(_bot, "queue", None)
    if isinstance(q_map, dict) and q_map:
        if include_slot_zero or is_any_stage_active():
            protected.add(next(iter(q_map.keys())))
    return protected


def get_first_pending_slot(
    items: list[tuple[Any, Any]],
    *,
    include_slot_zero: bool = True,
) -> tuple[int | None, Any | None]:
    """Return `(index, key)` of the first non-protected pending item in `items` (Stage 3 overlap-safe)."""
    if not items:
        return None, None
    # Protection depends only on slot zero and the active stage owners.
    # Rebuilding the entire queue would hash and allocate every pending item
    # even when the first eligible item is near the head.
    first_key, first_value = items[0]
    protected = get_protected_qids({first_key: first_value}, include_slot_zero=include_slot_zero)
    for idx, (k, _) in enumerate(items):
        if k not in protected:
            return idx, k
    return None, None


_active_temp_paths = Counter()
_temp_path_lock = RLock()


def _runtime_path(path):
    return os.path.normcase(os.path.realpath(os.fsdecode(path)))


def protect_temp_path(*paths):
    """Reference-count normalized leases until explicit release or task exit."""
    task = asyncio.current_task()
    lease = {_runtime_path(path) for path in paths if path}
    with _temp_path_lock:
        _active_temp_paths.update(lease)

    def release(done=None):
        with _temp_path_lock:
            for path in lease:
                _active_temp_paths[path] -= 1
                if not _active_temp_paths[path]:
                    del _active_temp_paths[path]
            lease.clear()
        if done is None:
            task.remove_done_callback(release)

    task.add_done_callback(release)
    return release


@contextmanager
def claim_unleased_path(path, observed):
    """Serialize final lease and inode checks with a cooperative removal."""
    normalized = _runtime_path(path)
    with _temp_path_lock:
        protected = any(
            normalized == owner
            or normalized.startswith(owner.rstrip(os.sep) + os.sep)
            or owner.startswith(normalized.rstrip(os.sep) + os.sep)
            for owner in _active_temp_paths
        )
        if protected:
            yield False
            return
        current = os.lstat(path)
        yield (observed.st_dev, observed.st_ino, observed.st_ctime_ns) == (
            current.st_dev, current.st_ino, current.st_ctime_ns,
        )


def get_protected_runtime_paths(
    valid_queue_ids: Iterable[Any] | None = None,
    *,
    include_journal: bool = True,
) -> set[str]:
    """Snapshot active ownership. Callers must abandon deletion on discovery errors."""
    from bot.utils.bot_utils import OK, encode_info, encode_job
    from bot.utils.track_utils import _TRACK_SESSIONS
    from bot.workers.auto.pipeline import upload_pipeline
    from bot.workers.downloaders.dl_helpers import prefetch_manager
    from bot.workers.encoders.encode import get_all_active_encoders

    from bot.utils.sub_utils import _PENDING_EXTERNAL_SUBS
    from bot.workers.uploaders.coordinator import _SPLIT_UPLOAD_STATES

    paths = set(upload_pipeline.active_paths())
    with _temp_path_lock:
        paths.update(_active_temp_paths)
    paths.update(st.get("split_dir") for st in list(_SPLIT_UPLOAD_STATES.values()))
    paths.update(st.get("dir") or st.get("path") for st in list(_PENDING_EXTERNAL_SUBS.values()))
    paths.update(m["web_subtitle"] for m in list(_bot.queue_meta.values()) if isinstance(m, dict) and m.get("web_subtitle"))
    if include_journal:
        from bot.utils.journal_utils import get_protected_journal_paths

        paths.update(
            get_protected_journal_paths(valid_queue_ids=valid_queue_ids, strict=True)
        )
    for _, info in prefetch_manager.ready_snapshot():
        paths.update((info.get("ready_path"), info.get("dl_path")))
    for stage in list(prefetch_manager.stage_paths.values()):
        paths.update((stage, f"{stage}.temp"))
    for session in list(_TRACK_SESSIONS.values()):
        paths.add(session.get("work_dir"))
    for record in list(OK.values()):
        if not isinstance(record, tuple) or len(record) < 3:
            continue
        obj, src, dest = record[:3]
        for item in (src, dest, getattr(obj, "path", None)):
            if isinstance(item, (str, os.PathLike)) and item:
                paths.update((item, f"{item}.temp"))
        if getattr(obj, "workspace_root", None) and not getattr(obj, "path", None):
            paths.add(obj.workspace_root)
    if get_all_active_encoders() or encode_job.busy or encode_info.queue_id is not None:
        paths.update(("downloads", "encode", "mux", "temp"))
    return {os.path.normcase(os.path.realpath(p)) for p in paths if p}


def resolve_qm_token(
    token_or_idx: str,
    items: list[tuple[Any, Any]],
    active_id: Any = None,
) -> tuple[int | None, Any]:
    """Resolve an immutable queue token (or legacy numeric index) to `(current_idx, key)` if still pending."""
    raw = str(token_or_idx or "").strip()
    if not raw:
        return None, None
    in_flight = _in_flight_upload_qids()
    if raw in _QM_TOK_TO_KEY:
        target_key = _QM_TOK_TO_KEY[raw]
        for idx, (k, _) in enumerate(items):
            if k == target_key:
                if idx == 0 or (active_id is not None and k == active_id) or k in in_flight:
                    return None, None
                return idx, k
        return None, None
    if raw.startswith("k"):
        return None, None
    if raw.isdigit():
        idx = int(raw)
        if idx < 1 or idx >= len(items):
            return None, None
        k = items[idx][0]
        if (active_id is not None and k == active_id) or k in in_flight:
            return None, None
        return idx, k
    return None, None


def _queue_eta_encoder(qid):
    """Only use live progress belonging to this active queue job."""
    from bot.workers.auto import job_control
    from bot.workers.encoders.encode import get_all_active_encoders

    running = job_control.active
    job = getattr(running, "job", None)
    if qid is None or running is None or running.stage != "encode" or getattr(job, "queue_id", None) != qid:
        return None
    owner = getattr(job, "encode", None)
    owner_id = getattr(job, "_id", None)
    for encoder in get_all_active_encoders():
        if encoder is owner or (owner_id and getattr(encoder, "enc_id", None) == str(owner_id)):
            return encoder
    return None


def _queue_encoder_remaining(encoder) -> float | None:
    if encoder is None:
        return None
    try:
        processed = encoder._progress_state.get_processed_seconds()
        elapsed = encoder._get_active_elapsed_seconds()
        remaining = encoder._compute_eta_seconds(processed, elapsed)
        if isinstance(remaining, bool):
            return None
        remaining = float(remaining)
        return remaining if math.isfinite(remaining) and remaining >= 0 else None
    except Exception:
        return None


def _estimate_queue_job(meta_map, qid, precomputed):
    meta = meta_map.get(qid) if isinstance(meta_map.get(qid), dict) else {}
    return estimate_job_seconds(
        meta.get("media_seconds"),
        preset=meta.get("preset"),
        codec=meta.get("vcodec") or meta.get("codec"),
        **({"size_bytes": meta["size_bytes"]} if meta.get("size_bytes") else {}),
        height=meta.get("height"),
        _precomputed=precomputed,
    )


def estimate_queue_totals(
    queue: dict, active_encoder: Any = None, *, _precomputed=None, _estimated_jobs=None,
    _retain_estimate_ids=None,
) -> dict:
    """Estimate remaining ETA and optionally retain per-job estimates for this render."""
    from bot.utils.bot_utils import encode_info as einfo

    keys = list(queue.keys()) if queue else []
    if not keys:
        return {
            "total_eta_s": 0,
            "eta_str": "00:00:00",
            "finish_clock": format_finish_clock(0),
            "approx": False,
            "job_count": 0,
        }

    meta_map = getattr(_bot, "queue_meta", None)
    if not isinstance(meta_map, dict):
        meta_map = {}

    active_key = getattr(einfo, "queue_id", None)
    if active_key not in queue:
        active_key = keys[0] if active_encoder is not None else None

    enc = active_encoder if active_encoder is not None else _queue_eta_encoder(active_key)

    precomputed = _precomputed if _precomputed is not None else compute_speed_averages()
    in_flight = _delivery_eta_qids()
    total_s = 0.0
    any_approx = False
    counted_jobs = 0

    for k in keys:
        if k in in_flight or (isinstance(meta_map.get(k),dict) and meta_map[k].get("host_paused")):
            continue
        counted_jobs += 1
        if k == active_key:
            rem_s = _queue_encoder_remaining(enc)
            if rem_s is not None:
                total_s += rem_s
                continue
        est_s, is_approx = _estimate_queue_job(meta_map, k, precomputed)
        if _estimated_jobs is not None and (_retain_estimate_ids is None or k in _retain_estimate_ids):
            _estimated_jobs[k] = (est_s, is_approx)
        total_s += est_s
        if is_approx:
            any_approx = True

    # Individually finite legacy estimates can still overflow in aggregate.
    # Keep the queue and its per-job results available without inventing a total.
    if not math.isfinite(total_s):
        return {
            "total_eta_s": None,
            "eta_str": "N/A",
            "finish_clock": "N/A",
            "approx": True,
            "job_count": counted_jobs,
        }
    total_int = max(0, int(round(total_s)))
    win_cfg = getattr(_bot, "encode_window", None)
    finish_clk = project_finish_clock_with_window(total_int, window_cfg=win_cfg)
    return {
        "total_eta_s": total_int,
        "eta_str": _format_stdr(total_int),
        "finish_clock": finish_clk,
        "approx": any_approx,
        "job_count": counted_jobs,
    }


def _extract_status_msg_ids(event):
    from bot.utils.msg_utils import extract_chat_id, extract_message_id

    try:
        cid = event.chat_id
    except AttributeError:
        cid = extract_chat_id(event)
    mid = getattr(event, "id", None)
    if mid is None:
        mid = extract_message_id(event)
    return cid, mid


async def q_dup_check(event):
    try:
        async with _queue_status_lock:
            if _bot.queue_status:
                cid, mid = _extract_status_msg_ids(event)
                _q_id = f"{cid} {mid}"
                check = True
                for q_id in list(_bot.queue_status):
                    if q_id == _q_id:
                        check = False
                        break
            else:
                check = True
    except Exception as exc:
        check = True
        await logger(exc)
    return check


async def queue_status(event):
    try:
        cid, mid = _extract_status_msg_ids(event)
        msg_ids_to_delete = []
        q_ids_to_remove = []
        async with _queue_status_lock:
            for q_id in list(_bot.queue_status):
                parts = str(q_id).split()
                if len(parts) != 2:
                    q_ids_to_remove.append(q_id)
                    continue
                _chat_id, _msg_id = parts
                if cid == int(_chat_id):
                    msg_ids_to_delete.append(int(_msg_id))
                    q_ids_to_remove.append(q_id)
            for q_id in q_ids_to_remove:
                try:
                    _bot.queue_status.remove(q_id)
                except ValueError:
                    pass
            _bot.queue_status.append(f"{cid} {mid}")
            while len(_bot.queue_status) > 256:
                _bot.queue_status.pop(0)

        if msg_ids_to_delete and cid is not None:
            try:
                await tg_gate.execute(
                    pyro.delete_messages,
                    cid,
                    msg_ids_to_delete,
                    max_retries=1,
                    raise_on_flood=False,
                )
            except Exception:
                pass
    except Exception as exc:
        await logger(exc)


async def get_queue_msg(page: int | None = None):
    msg = ""
    button = None
    cmd_s = conf.CMD_SUFFIX.strip()
    try:
        from bot.utils.bot_utils import encode_info as einfo

        async with queue_lock:
            queue_snap = dict(_bot.queue)
            first_key = next(iter(queue_snap), None)
            snapshot_active = getattr(einfo, "queue_id", None)
            in_flight = _in_flight_upload_qids()
            delivering = _delivery_eta_qids()
            excluded = in_flight | delivering
            requested = max(1, int(page if page is not None else PAGE_NO))
            prefix_limit = requested * STATUS_LIMIT
            # Count all jobs; only the cumulative prefix through this page
            # is needed after releasing the lock.
            pending_prefix = []
            total_pending = uploading_count = subtitle_holds = 0
            for idx, (key, entry) in enumerate(queue_snap.items()):
                meta = _bot.queue_meta.get(key)
                if isinstance(meta, dict) and meta.get("subtitle_missing"):
                    subtitle_holds += 1
                if key in in_flight:
                    uploading_count += 1
                if idx == 0 or (snapshot_active is not None and key == snapshot_active) or key in excluded:
                    continue
                if total_pending < prefix_limit:
                    pending_prefix.append((idx, key, entry))
                total_pending += 1
            i = len(queue_snap)
            pages = max(1, (total_pending + STATUS_LIMIT - 1) // STATUS_LIMIT)
            cur_page = min(pages, requested)
            slice_start = (cur_page - 1) * STATUS_LIMIT
            start_idx = slice_start + 1
            globals()["PAGES"] = pages
            globals()["PAGE_NO"] = cur_page
            globals()["STATUS_START"] = start_idx
            page_pairs = pending_prefix[slice_start : STATUS_LIMIT + slice_start]

        user_ids = set()
        for _, _, file in page_pairs:
            _, u_msg, _ = file
            user_id, _ = u_msg
            user_id = (
                777000 if not user_id or str(user_id).startswith("-100") else user_id
            )
            user_ids.add(user_id)

        users_map = {}
        if user_ids:
            async def _fetch_user(uid):
                try:
                    u = await tg_gate.get_cached_user(pyro, uid)
                    if u:
                        users_map[uid] = u
                except Exception:
                    pass

            await asyncio.gather(*[_fetch_user(uid) for uid in user_ids])

        # Both the header and the visible page describe this same queue
        # snapshot. Reuse job estimates instead of looking them up twice.
        _precomp = compute_speed_averages()
        estimated_jobs = {}
        page_end = slice_start + len(page_pairs)
        retain_estimate_ids = None
        # Early pages need only their cumulative prefix and the active fallback.
        # Do not build a near-full extra set for later pages.
        if page_end + 1 < len(queue_snap) // 2:
            retain_estimate_ids = {pending_prefix[index][1] for index in range(page_end)}
            active_fallback = getattr(einfo, "queue_id", None)
            if active_fallback not in queue_snap:
                active_fallback = first_key
            if active_fallback in queue_snap:
                retain_estimate_ids.add(active_fallback)
        q_totals = estimate_queue_totals(
            queue_snap, _precomputed=_precomp, _estimated_jobs=estimated_jobs,
            _retain_estimate_ids=retain_estimate_ids,
        )
        prefix_approx = "~" if q_totals["approx"] and q_totals["eta_str"] != "N/A" else ""
        finish_prefix = "" if q_totals["finish_clock"] == "N/A" else "~"
        upload_line = (
            f"<b>📤 Uploading (Stage 3):</b> <code>{uploading_count}</code>\n"
            if uploading_count > 0
            else ""
        )
        header = (
            f"<b>📋 Encoding Queue</b> (<code>{total_pending}</code> pending)\n"
            f"{upload_line}"
            f"<b>⏳ Queue ETA:</b> <code>{prefix_approx}{html_escape(q_totals['eta_str'])}</code> "
            f"(All finish {finish_prefix}<code>{html_escape(q_totals['finish_clock'])}</code>)\n\n"
        )
        footer = f"\n<b>📌 Tip:</b> Use <code>/clear{html_escape(cmd_s)} &lt;queue number&gt;</code> or tap <b>Manage Queue</b>."
        if total_pending <= STATUS_LIMIT:
            footer = f"<b>• Pending Tasks:</b> <code>{total_pending}</code>\n" + footer
        if subtitle_holds:
            header += f"<b>Subtitle needed:</b> {subtitle_holds}. Reattach in the dashboard.\n"
        max_body_units = 3850 - utf16_len(header) - utf16_len(footer)
        compact_note = "<i>Compact page. Use Manage Queue for details.</i>\n"
        compact_line_budget = (max_body_units - utf16_len(compact_note)) // max(1, len(page_pairs))

        # Precompute cumulative ETA & wall-clock finish per pending item (#8)
        meta_map_q = getattr(_bot, "queue_meta", None) or {}
        cum_eta_by_qid: dict[Any, tuple[int, str, bool]] = {}
        try:
            def page_estimate(qid):
                if qid not in estimated_jobs:
                    estimated_jobs[qid] = _estimate_queue_job(meta_map_q, qid, _precomp)
                return estimated_jobs[qid]

            _win_cfg = getattr(_bot, "encode_window", None)
            _active_k = getattr(einfo, "queue_id", None)
            if _active_k not in queue_snap:
                _active_k = first_key
            # The active owner may have changed during user lookups. Check
            # membership against the original exclusions, not the retained prefix.
            _was_excluded = (
                _active_k == first_key or _active_k == snapshot_active or _active_k in excluded
            )
            _running_s = 0.0
            if (_active_k is not None and _active_k in queue_snap
                    and _was_excluded and _active_k not in delivering):
                _rem_s = _queue_encoder_remaining(_queue_eta_encoder(_active_k))
                if _rem_s is not None:
                    _running_s += _rem_s
                else:
                    _a_est, _ = page_estimate(_active_k)
                    _running_s += _a_est
            # Only the displayed page needs finish clocks. Earlier rows still
            # contribute to its cumulative ETA; later rows contribute only
            # to the separate whole-queue summary.
            for index, (_, pk, _) in enumerate(pending_prefix[:page_end]):
                p_est, p_appx = page_estimate(pk)
                _running_s += p_est
                if index < slice_start:
                    continue
                p_clk = (
                    project_finish_clock_with_window(int(round(_running_s)), window_cfg=_win_cfg)
                    if math.isfinite(_running_s) else "N/A"
                )
                cum_eta_by_qid[pk] = (max(0, int(round(p_est))), p_clk, bool(p_appx))
        except Exception:
            cum_eta_by_qid = {}

        detailed_rows = []
        compact_rows = []
        for _no, (chat_id, msg_id), file in page_pairs:
            file_name, u_msg, ver_fil = file
            user_id, message = u_msg
            user_id = (
                777000 if not user_id or str(user_id).startswith("-100") else user_id
            )
            user = users_map.get(user_id)
            user_name = user.first_name if user else "Unknown"
            ver, fil, mode, rname, ani_uri = ver_fil

            if fil and len(fil.split("\n")) > 2:
                rm, ftag, ctag = fil.split("\n", maxsplit=2)
                fil_str = f"[-rm: {rm}, -tf: {ftag}, -tc: {ctag}]"
            else:
                fil_str = str(fil)

            q_key = (chat_id, msg_id)
            q_meta = meta_map_q.get(q_key) if isinstance(meta_map_q.get(q_key), dict) else {}
            badges = []
            q_pri = q_meta.get("priority", 1)
            if q_pri == 2:
                badges.append("🔺 HIGH")
            elif q_pri == 0:
                badges.append("🔻 LOW")
            if q_meta.get("preset"):
                badges.append(f"[{q_meta['preset']}]")
            if mode[1].lower() == "batch.":
                badges.append("[Batch]")
            if rname:
                short_r = (str(rname)[:36] + "…") if len(str(rname)) > 36 else str(rname)
                badges.append(f"[Rename: {short_r}]")
            if not ani_uri[0]:
                badges.append("[No AniList]")
            badge_txt = f" <i>{html_escape(' '.join(badges))}</i>" if badges else ""
            user_link = f'<a href="tg://user?id={user_id}">{html_escape(user_name)}</a>'

            disp_fn = str(file_name or "file")
            if len(disp_fn) > 80:
                disp_fn = disp_fn[:79] + "…"
            fil_disp = fil_str[:80] + ("…" if len(fil_str) > 80 else "")
            eta_info = cum_eta_by_qid.get(q_key)
            eta_suffix = ""
            if eta_info is not None:
                e_sec, e_clk, e_appx = eta_info
                e_pref = "~" if e_appx else ""
                eta_suffix = (
                    f" | <b>ETA:</b> <code>{e_pref}{html_escape(_format_stdr(e_sec))}</code> "
                    f"(<code>{'~' if e_clk != 'N/A' else ''}{html_escape(e_clk)}</code>)"
                )

            entry_txt = (
                f"<b>{_no}.</b> <code>{html_escape(disp_fn)}</code>{badge_txt}\n"
                f"  ├ <b>Filter:</b> <code>{html_escape(fil_disp)}</code> | <b>Ver:</b> <code>{html_escape(ver)}</code>\n"
                f"  └ <b>Added by:</b> {user_link}{eta_suffix}\n\n"
            )
            detailed_rows.append(entry_txt)
            prefix, suffix = f"<b>{_no}.</b> <code>", "</code>\n"
            # A character in the filename can take up to six units once HTML-escaped.
            name_budget = max(1, min(48, (compact_line_budget - utf16_len(prefix + suffix)) // 6))
            short_name = disp_fn if len(disp_fn) <= name_budget else disp_fn[:name_budget - 1] + "…"
            compact_rows.append(prefix + html_escape(short_name) + suffix)

        body = "".join(detailed_rows)
        if utf16_len(body) > max_body_units:
            body = compact_note + "".join(compact_rows)
        if not body and not subtitle_holds:
            return None, None
        msg = header + body + footer
        manager_btn = (
            ui_button("🛠 Manage Queue", data="qm_open_1", style="primary")
            if cur_page == 1
            else ui_button("🛠 Manage Queue", data=f"qm_open_1_{cur_page}", style="primary")
        )
        if total_pending > STATUS_LIMIT:
            prev_p = pages if cur_page <= 1 else cur_page - 1
            next_p = 1 if cur_page >= pages else cur_page + 1
            btn_prev = ui_button("◀️ Prev", data=f"qpage_{prev_p}", style="primary")
            btn_info = ui_button(f"📄 {cur_page}/{pages} ({total_pending})", data=f"qpage_{cur_page}")
            btn_next = ui_button("Next ▶️", data=f"qpage_{next_p}", style="primary")
            button = [
                [btn_prev, btn_info, btn_next],
                [
                    ui_button("🔄 Refresh", data=f"qpage_{cur_page}", style="default"),
                    manager_btn,
                ],
            ]
        elif i > 1:
            button = [
                [
                    ui_button("🔄 Refresh", data=f"qpage_{cur_page}", style="default"),
                    manager_btn,
                ]
            ]

    except Exception as exc:
        await logger(exc)
        msg = "__An error occurred.__"
    return msg, button


async def turn_page(event):
    try:
        from bot.utils.msg_utils import edit_message

        user_id, _, _, raw_data = extract_callback_identity(event)
        if not user_is_allowed(user_id):
            return await safe_callback_answer(
                event, "You're not allowed to do this!", show_alert=True
            )

        target_page: int | None = None
        toast = "Refreshed"
        raw_str = str(raw_data or "").strip()

        if raw_str.startswith("qpage_"):
            try:
                target_page = max(1, int(raw_str.split("_", 1)[1]))
            except (ValueError, IndexError):
                target_page = 1
            toast = f"Page {target_page}"
        else:
            if hasattr(event, "pattern_match") and event.pattern_match:
                try:
                    data = event.pattern_match.group(1).decode().strip()
                except Exception:
                    data = str(event.pattern_match.group(1)).strip()
            else:
                data = raw_str.replace("status", "").strip()

            if data not in ("next", "prev", "refresh"):
                return await safe_callback_answer(event, "📄 Page indicator")

            global STATUS_START, PAGE_NO, PAGES
            async with queue_lock:
                total_pending = _pending_queue_count()
                PAGES = max(1, (total_pending + STATUS_LIMIT - 1) // STATUS_LIMIT)
                if data == "next":
                    PAGE_NO = 1 if PAGE_NO >= PAGES else PAGE_NO + 1
                elif data == "prev":
                    PAGE_NO = PAGES if PAGE_NO <= 1 else PAGE_NO - 1
                STATUS_START = ((PAGE_NO - 1) * STATUS_LIMIT) + 1
                target_page = PAGE_NO
            toast = f"{data}…"

        await safe_callback_answer(event, toast)
        q_msg, q_btns = await get_queue_msg(page=target_page)
        await edit_message(
            event,
            q_msg or "<b>📋 Queue is empty.</b>",
            buttons=q_btns or [],
            force=True,
            min_interval=0.0,
            parse_mode="html",
            disable_preview=True,
        )

    except Exception as _exc:
        await logger(_exc)
        await safe_callback_answer(event, "Failed to update queue view.", show_alert=True)


# ======================================================================
# E-13: Interactive Paginated Queue Inline Manager (`qm_*`)
# ======================================================================

_QM_PAGE_SIZE = 5


def _pending_queue_snapshot(items: list[tuple[Any, Any]] | None = None) -> list[tuple[int, Any, Any]]:
    """Return `[(actual_index, key, entry), ...]` for pending (non-active, index >= 1) items."""
    from bot.utils.bot_utils import encode_info as einfo

    src = items if items is not None else list((_bot.queue or {}).items())
    active_id = getattr(einfo, "queue_id", None)
    in_flight = _in_flight_upload_qids()
    pending = []
    for idx, (k, val) in enumerate(src):
        if idx == 0 or (active_id is not None and k == active_id) or k in in_flight:
            continue
        pending.append((idx, k, val))
    return pending


def _pending_queue_count() -> int:
    """Count pending rows directly from the queue and small exclusion set."""
    from bot.utils.bot_utils import encode_info as einfo

    queue = _bot.queue or {}
    if not queue:
        return 0
    first = next(iter(queue))
    active = getattr(einfo, "queue_id", None)
    excluded = 1 + int(active is not None and active != first and active in queue)
    excluded += sum(
        key != first and (active is None or key != active) and key in queue
        for key in _in_flight_upload_qids()
    )
    return len(queue) - excluded


def _pending_queue_page(page, items=None):
    """Count pending jobs but retain only the requested/clamped last page."""
    from bot.utils.bot_utils import encode_info as einfo

    src = items if items is not None else (_bot.queue or {}).items()
    active_id = getattr(einfo, "queue_id", None)
    in_flight = _in_flight_upload_qids()
    count = 0
    selected = []
    last = []
    requested = 1
    start = 0
    stop = _QM_PAGE_SIZE
    for idx, (key, entry) in enumerate(src):
        if idx == 0 or (active_id is not None and key == active_id) or key in in_flight:
            continue
        if count == 0:
            requested = max(1, int(page))
            start = (requested - 1) * _QM_PAGE_SIZE
            stop = start + _QM_PAGE_SIZE
        if count < start:
            # If the requested page is out of range, the latest whole/partial
            # page is the correct clamped result.
            if count % _QM_PAGE_SIZE == 0:
                last.clear()
            last.append((idx, key, entry))
        elif count < stop:
            selected.append((idx, key, entry))
        count += 1
    pages = max(1, (count + _QM_PAGE_SIZE - 1) // _QM_PAGE_SIZE)
    return count, min(requested, pages), pages, selected or last


def render_queue_manager_page(
    page: int = 1,
    *,
    items: list[tuple[Any, Any]] | None = None,
) -> tuple[str, list[list[Any]]]:
    """Render compact interactive page of pending jobs with immutable token buttons."""
    pending_count, cur_page, total_pages, slice_items = _pending_queue_page(page, items)
    if not pending_count:
        return (
            "<b>🛠 Queue Manager</b>\n\n<i>No pending jobs available to manage.</i>",
            [[ui_button("⬅️ Back to Queue", data="qm_back", style="primary")]],
        )

    from bot.workers.handlers.queue import _get_item_priority

    meta_map = getattr(_bot, "queue_meta", None) or {}

    lines = [f"<b>🛠 Queue Manager</b> (Page <code>{cur_page}/{total_pages}</code> · <code>{pending_count}</code> pending)\n"]
    pick_row = []
    for actual_idx, key, entry in slice_items:
        fname = str(entry[0])
        short_fn = fname[:52] + ("…" if len(fname) > 52 else "")
        meta = meta_map.get(key) if isinstance(meta_map.get(key), dict) else {}
        tags = []
        priority = _get_item_priority(meta_map, key)
        if priority == 2:
            tags.append("🔺HIGH")
        elif priority == 0:
            tags.append("🔻LOW")
        if meta.get("preset"):
            tags.append(f"[{meta['preset']}]")
        if meta.get("target_size_label"):
            tags.append(f"[🎯 {meta['target_size_label']}]")
        tag_str = f" <i>{html_escape(' '.join(tags))}</i>" if tags else ""
        lines.append(f"<b>#{actual_idx}.</b> <code>{html_escape(short_fn)}</code>{tag_str}")
        tok = register_qm_key(key)
        pick_row.append(ui_button(f"#{actual_idx}", data=f"qm_sel_{tok}_{cur_page}", style="primary"))

    lines.append("\n<i>Tap a job number below to promote, change preset, or remove.</i>")

    buttons: list[list[Any]] = [pick_row]
    if total_pages > 1:
        prev_p = total_pages if cur_page == 1 else cur_page - 1
        next_p = 1 if cur_page == total_pages else cur_page + 1
        buttons.append([
            ui_button("◀️ Prev", data=f"qm_p_{prev_p}", style="default"),
            ui_button(f"📄 {cur_page}/{total_pages}", data="noop"),
            ui_button("Next ▶️", data=f"qm_p_{next_p}", style="default"),
        ])
    buttons.append([
        ui_button("⬅️ Back to Queue", data="qm_back", style="default"),
        ui_button("✖️ Close", data="qm_close", style="danger"),
    ])
    return "\n".join(lines), buttons


def render_queue_item_actions(
    idx_or_tok: Any,
    page: int = 1,
    *,
    items: list[tuple[Any, Any]] | None = None,
) -> tuple[str, list[list[Any]]]:
    """Render 1-tap action card (`Move Top`, `Change Preset`, `Remove`) using immutable queue token."""
    from bot.utils.bot_utils import encode_info as einfo
    from bot.utils.bot_utils import hbs
    from bot.utils.queue_intel import _positive
    from bot.workers.handlers.queue import _get_item_priority

    src = items if items is not None else list((_bot.queue or {}).items())
    active_id = getattr(einfo, "queue_id", None)
    idx, key = resolve_qm_token(str(idx_or_tok), src, active_id=active_id)
    if idx is None or key is None:
        return render_queue_manager_page(page, items=src)

    entry = src[idx][1]
    tok = register_qm_key(key)
    fname = str(entry[0])
    meta_map = getattr(_bot, "queue_meta", None) or {}
    raw_meta = meta_map.get(key)
    meta = raw_meta if isinstance(raw_meta, dict) else {}
    pre = meta.get("preset") or "Default (ffmpeg.txt)"
    # Legacy restored measurements may be absent, invalid or non-finite.
    # Unknown values must not prevent accessing the other job controls.
    size = _positive(meta.get("size_bytes"))
    seconds = _positive(meta.get("media_seconds"))
    sz = (hbs(int(size)) or "-") if size else "-"
    dur = _format_stdr(int(seconds)) if seconds else "-"
    tgt = meta.get("target_size_label") or "-"
    pri_val = _get_item_priority(meta_map, key)
    pri_lbl = "🔺 HIGH" if pri_val == 2 else ("🔻 LOW" if pri_val == 0 else "Normal")

    html = (
        f"<b>🎛 Managing Job <code>#{idx}</code></b>\n"
        f"<code>{html_escape(fname[:120])}</code>\n\n"
        f"• <b>Preset:</b> <code>{html_escape(pre)}</code> | <b>Priority:</b> <code>{pri_lbl}</code>\n"
        f"• <b>Size / Duration:</b> <code>{html_escape(sz)}</code> | <code>{html_escape(dur)}</code>\n"
        f"• <b>Target Size:</b> <code>{html_escape(tgt)}</code>"
    )
    buttons = [
        [
            ui_button("⬆️ Move Top (#1)", data=f"qm_top_{tok}_{page}", style="primary"),
            ui_button("🎛 Change Preset", data=f"qm_pre_{tok}_{page}", style="success"),
        ],
        [
            ui_button("🗑 Remove Job", data=f"qm_del_{tok}_{page}", style="danger"),
            ui_button("⬅️ Back", data=f"qm_p_{page}", style="default"),
        ],
    ]
    return html, buttons


def render_queue_item_presets(
    idx_or_tok: Any,
    page: int = 1,
    *,
    items: list[tuple[Any, Any]] | None = None,
) -> tuple[str, list[list[Any]]]:
    """Render compact preset picker buttons for pending job using immutable queue token."""
    from bot.utils.bot_utils import encode_info as einfo
    from bot.utils.preset_utils import load_presets

    src = items if items is not None else list((_bot.queue or {}).items())
    active_id = getattr(einfo, "queue_id", None)
    idx, key = resolve_qm_token(str(idx_or_tok), src, active_id=active_id)
    if idx is None or key is None:
        return render_queue_manager_page(page, items=src)

    entry = src[idx][1]
    tok = register_qm_key(key)
    meta_map = getattr(_bot, "queue_meta", None) or {}
    raw_meta = meta_map.get(key)
    if key in meta_map and not isinstance(raw_meta, dict) and raw_meta:
        # Display-only recovery must not invite overwriting opaque legacy
        # metadata via the preset mutation path.
        return (
            "<b>🎛 Preset unavailable</b>\n\n<i>Job metadata could not be read. "
            "Go back to manage the job.</i>",
            [[ui_button("⬅️ Back", data=f"qm_sel_{tok}_{page}", style="default")]],
        )
    presets = load_presets()
    cur_pre = raw_meta.get("preset") if isinstance(raw_meta, dict) else None
    html = (
        f"<b>🎛 Select Preset for Job <code>#{idx}</code></b>\n"
        f"<code>{html_escape(str(entry[0])[:100])}</code>\n"
        f"<i>Current: <code>{html_escape(cur_pre or 'Default')}</code></i>"
    )
    buttons: list[list[Any]] = []
    row: list[Any] = []
    for pname in list(presets.keys())[:10]:
        cb = f"qm_setp_{tok}_{page}_{pname}"
        if len(cb.encode("utf-8")) > 64:
            continue
        lbl = f"✓ {pname}" if pname == cur_pre else pname
        row.append(ui_button(lbl, data=cb, style="success" if pname == cur_pre else "primary"))
        if len(row) == 2:
            buttons.append(row)
            row = []
    if row:
        buttons.append(row)
    buttons.append([
        ui_button("🔄 Reset to Default", data=f"qm_setp_{tok}_{page}_-", style="default"),
        ui_button("⬅️ Back", data=f"qm_sel_{tok}_{page}", style="default"),
    ])
    return html, buttons


async def handle_queue_manage_callback(client, query):
    """Callback handler for `qm_*` Interactive Queue Manager inline buttons."""
    from bot.utils.batch_utils import clean_batch
    from bot.utils.bot_utils import encode_info as einfo
    from bot.utils.db_utils import save2db, save2db_queue_and_batches
    from bot.utils.msg_utils import edit_message
    from bot.workers.downloaders.dl_helpers import cancel_prefetch

    user_id, chat_id, msg_id, data = extract_callback_identity(query)
    if not user_is_allowed(user_id):
        return await safe_callback_answer(query, "You're not allowed to do this!", show_alert=True)

    manage_set = getattr(_bot, "queue_manage_msgs", None)
    if not isinstance(manage_set, set):
        manage_set = set()
        _bot.queue_manage_msgs = manage_set
    return_pages = getattr(_bot, "queue_manage_return_pages", None)
    if not isinstance(return_pages, dict):
        return_pages = {}
        _bot.queue_manage_return_pages = return_pages
    if len(manage_set) > 200 or len(return_pages) > 200:
        manage_set.clear()
        return_pages.clear()

    message_key = (chat_id, msg_id)
    raw = str(data or "").strip()
    if raw == "qm_close":
        manage_set.discard(message_key)
        return_pages.pop(message_key, None)
        await safe_callback_answer(query, "Closed.")
        await edit_message(query, "<b>🛠 Queue Manager Closed.</b>", buttons=[], force=True, min_interval=0.0, parse_mode="html")
        return

    if raw == "qm_back":
        manage_set.discard(message_key)
        return_page = return_pages.pop(message_key, None)
        await safe_callback_answer(query, "Back to queue.")
        q_msg, q_btns = await get_queue_msg(page=return_page)
        await edit_message(
            query,
            q_msg or "<b>📋 Queue is empty.</b>",
            buttons=q_btns or [],
            force=True,
            min_interval=0.0,
            parse_mode="html",
            disable_preview=True,
        )
        return

    if raw.startswith("qm_open_") or raw.startswith("qm_p_"):
        manage_set.add(message_key)
        parts = raw.split("_")
        try:
            page = int(parts[2])
        except (ValueError, IndexError):
            page = 1
        if raw.startswith("qm_open_"):
            try:
                origin_page = max(1, int(parts[3]))
            except (ValueError, IndexError):
                origin_page = 1
            return_pages[message_key] = origin_page
        async with queue_lock:
            # Page-only rendering is synchronous and retains at most one
            # window; do not snapshot every queue entry for five buttons.
            html, btns = render_queue_manager_page(page)
        await safe_callback_answer(query, f"Page {page}")
        await edit_message(query, html, buttons=btns, force=True, min_interval=0.0, parse_mode="html", disable_preview=True)
        return

    def _can_manage_item(item_entry) -> bool:
        if user_is_owner(user_id):
            return True
        if isinstance(item_entry, (list, tuple)) and len(item_entry) > 1 and isinstance(item_entry[1], (list, tuple)) and item_entry[1]:
            return item_entry[1][0] == user_id
        return False

    if raw.startswith("qm_sel_"):
        manage_set.add((chat_id, msg_id))
        parts = raw.split("_")
        if len(parts) < 4:
            return await safe_callback_answer(query, "Invalid queue selection.", show_alert=True)
        tok, page = parts[2], int(parts[3]) if parts[3].isdigit() else 1
        async with queue_lock:
            snap = list((_bot.queue or {}).items())
            idx, key = resolve_qm_token(tok, snap, active_id=getattr(einfo, "queue_id", None))
        if idx is None or key is None:
            html, btns = render_queue_manager_page(page, items=snap)
            await safe_callback_answer(query, "Job already started or removed.", show_alert=True)
            await edit_message(query, html, buttons=btns, force=True, min_interval=0.0, parse_mode="html", disable_preview=True)
            return
        if not _can_manage_item(snap[idx][1]):
            return await safe_callback_answer(query, "Only the owner or submitter can manage this job.", show_alert=True)
        html, btns = render_queue_item_actions(register_qm_key(key), page, items=snap)
        await safe_callback_answer(query, f"Job #{idx}")
        await edit_message(query, html, buttons=btns, force=True, min_interval=0.0, parse_mode="html", disable_preview=True)
        return

    if raw.startswith("qm_pre_"):
        parts = raw.split("_")
        if len(parts) < 4:
            return await safe_callback_answer(query, "Invalid selection.", show_alert=True)
        tok, page = parts[2], int(parts[3]) if parts[3].isdigit() else 1
        async with queue_lock:
            snap = list((_bot.queue or {}).items())
            idx, key = resolve_qm_token(tok, snap, active_id=getattr(einfo, "queue_id", None))
        if idx is None or key is None:
            html, btns = render_queue_manager_page(page, items=snap)
            await safe_callback_answer(query, "Job already started or removed.", show_alert=True)
            await edit_message(query, html, buttons=btns, force=True, min_interval=0.0, parse_mode="html", disable_preview=True)
            return
        if not _can_manage_item(snap[idx][1]):
            return await safe_callback_answer(query, "Only the owner or submitter can manage this job.", show_alert=True)
        html, btns = render_queue_item_presets(register_qm_key(key), page, items=snap)
        await safe_callback_answer(query, "Select preset")
        await edit_message(query, html, buttons=btns, force=True, min_interval=0.0, parse_mode="html", disable_preview=True)
        return

    async def persistence_alert():
        await safe_callback_answer(query, QUEUE_SAVE_ERROR, show_alert=True)

    if raw.startswith(("qm_setp_", "qm_pset_")):
        parts = raw.split("_", 4)
        if len(parts) < 5:
            return await safe_callback_answer(query, "Invalid preset action.", show_alert=True)
        tok = parts[2]
        page = int(parts[3]) if parts[3].isdigit() else 1
        chosen = parts[4]
        if chosen != "-":
            from bot.utils.preset_utils import load_presets

            avail_presets = await asyncio.to_thread(load_presets)
            chosen_low = chosen.strip().lower()
            if chosen_low not in avail_presets:
                return await safe_callback_answer(query, f"Unknown preset '{chosen}'.", show_alert=True)
            chosen = chosen_low
        target_tok = None
        denied = False
        blocked_msg = None
        async with report_cancelled_queue_save(persistence_alert), queue_lock:
            items = list(_bot.queue.items())
            idx, key = resolve_qm_token(tok, items, active_id=getattr(einfo, "queue_id", None))
            if idx is None or key is None:
                snap = items
            elif not _can_manage_item(items[idx][1]):
                denied = True
                snap = items
            else:
                from bot.workers.uploaders.receipts import has_receipt_state

                cur_meta = (_bot.queue_meta or {}).get(key)
                if key in get_protected_qids(_bot.queue):
                    blocked_msg = "Cannot change preset for an active or in-flight job."
                    snap = items
                elif has_receipt_state(cur_meta):
                    blocked_msg = "Cannot change preset while delivery receipts exist."
                    snap = items
                else:
                    meta = dict(cur_meta or {})
                    explicit = [
                        str(x).strip().lower()
                        for x in (meta.get("explicit_fields") or [])
                        if str(x).strip()
                    ]
                    if "preset" not in explicit:
                        explicit.append("preset")
                    meta["explicit_fields"] = explicit
                    if chosen == "-":
                        meta.pop("preset", None)
                        toast = f"Job #{idx} preset reset to Default"
                    else:
                        meta["preset"] = chosen
                        toast = f"Job #{idx} preset → {chosen}"
                    bump_queue_version()
                    # Only this metadata row changes. Reuse the same locked
                    # queue-order snapshot for rendering after persistence.
                    saved = await persist_queue_metadata_locked(key, meta, save2db)
                    target_tok = register_qm_key(key)
                    snap = items
        if denied:
            return await safe_callback_answer(query, "Only the owner or submitter can modify this job.", show_alert=True)
        if blocked_msg:
            return await safe_callback_answer(query, blocked_msg, show_alert=True)
        if target_tok is None:
            html, btns = render_queue_manager_page(page, items=snap)
            await safe_callback_answer(query, "Job already started or removed.", show_alert=True)
            await edit_message(query, html, buttons=btns, force=True, min_interval=0.0, parse_mode="html", disable_preview=True)
            return
        if not saved:
            return await persistence_alert()
        html, btns = render_queue_item_actions(target_tok, page, items=snap)
        await safe_callback_answer(query, toast)
        await edit_message(query, html, buttons=btns, force=True, min_interval=0.0, parse_mode="html", disable_preview=True)
        return

    if raw.startswith("qm_top_"):
        parts = raw.split("_")
        if len(parts) < 4:
            return await safe_callback_answer(query, "Invalid move.", show_alert=True)
        tok = parts[2]
        old_next_key = None
        moved = False
        stale = False
        denied = False
        moved_idx = None
        async with report_cancelled_queue_save(persistence_alert), queue_lock:
            items = list(_bot.queue.items())
            active_id = getattr(einfo, "queue_id", None)
            idx, key = resolve_qm_token(tok, items, active_id=active_id)
            if idx is None or key is None:
                stale = True
                snap = items
            elif not _can_manage_item(items[idx][1]):
                denied = True
                snap = items
            else:
                dst, old_next_key = get_first_pending_slot(items, include_slot_zero=True)
                if dst is not None and dst < len(items) and idx != dst:
                    before = QueueSnapshot()
                    item = items.pop(idx)
                    items.insert(dst, item)
                    _bot.queue.clear()
                    _bot.queue.update(items)
                    bump_queue_version()
                    saved = await before.persist(save2db)
                    moved = True
                    moved_idx = idx
                snap = list(_bot.queue.items())
        if denied:
            return await safe_callback_answer(query, "Only the owner or submitter can move this job.", show_alert=True)
        if stale:
            html, btns = render_queue_manager_page(1, items=snap)
            await safe_callback_answer(query, "Job already started or removed.", show_alert=True)
            await edit_message(query, html, buttons=btns, force=True, min_interval=0.0, parse_mode="html", disable_preview=True)
            return
        if moved:
            if not saved:
                return await persistence_alert()
            if old_next_key is not None:
                cancel_prefetch(target_qid=old_next_key, preserve_ready=True)
            toast = f"Moved job #{moved_idx} to top!"
        else:
            toast = "Already at top or protected."
        html, btns = render_queue_manager_page(1, items=snap)
        await safe_callback_answer(query, toast)
        await edit_message(query, html, buttons=btns, force=True, min_interval=0.0, parse_mode="html", disable_preview=True)
        return

    if raw.startswith("qm_del_"):
        parts = raw.split("_")
        if len(parts) < 4:
            return await safe_callback_answer(query, "Invalid remove.", show_alert=True)
        tok = parts[2]
        page = int(parts[3]) if parts[3].isdigit() else 1
        removed_key = None
        removed_idx = None
        denied = False
        committed = False

        async def report_uncommitted_removal():
            if not committed:
                await persistence_alert()

        async with report_cancelled_queue_save(report_uncommitted_removal), queue_lock, batch_lock:
            items = list(_bot.queue.items())
            active_id = getattr(einfo, "queue_id", None)
            idx, key = resolve_qm_token(tok, items, active_id=active_id)
            if idx is not None and key is not None:
                if not _can_manage_item(items[idx][1]):
                    denied = True
                else:
                    from bot.workers.handlers.queue import _remove_job_metadata, remove_active_queue_uid

                    removed_key = key
                    removed_idx = idx
                    before = QueueSnapshot(deleting=True)
                    _bot.queue.pop(key)
                    _remove_job_metadata([key])
                    await clean_batch(key=key)
                    saved = await before.persist(save2db_queue_and_batches, finalize_removals=False)
                    if saved:
                        committed = True
                        removed = before.record_removals()
                        remove_active_queue_uid(key)
                        cancel_prefetch(target_qid=key)
                        bump_queue_version()
                        await before.discard_removed_subtitles(removed)
            snap = list(_bot.queue.items())
        if denied:
            return await safe_callback_answer(query, "Only the owner or submitter can remove this job.", show_alert=True)
        if removed_key is not None:
            if not saved:
                return await persistence_alert()
            toast = f"Removed job #{removed_idx} from queue."
        else:
            html, btns = render_queue_manager_page(page, items=snap)
            await safe_callback_answer(query, "Job already started or removed.", show_alert=True)
            await edit_message(query, html, buttons=btns, force=True, min_interval=0.0, parse_mode="html", disable_preview=True)
            return
        html, btns = render_queue_manager_page(page, items=snap)
        await safe_callback_answer(query, toast)
        await edit_message(query, html, buttons=btns, force=True, min_interval=0.0, parse_mode="html", disable_preview=True)
        return

    await safe_callback_answer(query, "Unknown queue action.")


def parse_tagged_episode(
    filename: str, *, parsed_episode=None
) -> tuple[str, str | None, str] | None:
    """Read a complete episode tag or restore a parser-truncated release suffix."""
    import re

    match = re.search(
        r"(?:^|[ ._\-])(?:s(\d+)[ ._-]*)?e(?:p(?:isode)?)?[ ._-]*(\d+(?:[.٫]\d+)?)(?=$|[ ._\-\[\]()])",
        filename,
        flags=re.IGNORECASE,
    )
    if match:
        season, episode = match.groups()
        return filename[:match.start()].strip(), season, episode.replace("٫", ".")

    # A spaced dash is a common release delimiter. Require corroboration from
    # the release parser so audio labels or title numbers do not become episodes.
    if parsed_episode is None:
        return None
    suffix = re.search(
        r"\s+[-–—]\s+(\d+[.٫]\d+)"
        r"(?=\s*(?:\[[^\]\r\n]+\]\s*|\([^\)\r\n]+\)\s*)*"
        r"(?:\.(?:mkv|mp4|m4v|avi|webm|mov|ts))?$)",
        filename,
        flags=re.IGNORECASE,
    )
    if suffix is None:
        return None
    episode = suffix[1].replace("٫", ".")
    if str(parsed_episode).replace("٫", ".") not in (episode, episode.split(".", 1)[0]):
        return None
    prefix = filename[:suffix.start()].strip()
    title = re.sub(r"^(?:\s*\[[^\]]+\])+\s*", "", prefix).strip()
    return title or prefix, None, episode


def natural_episode_sort_key(filename):
    """Group by title and order episodes numerically, even with mixed release tags."""
    import re
    from decimal import Decimal
    import anitopy

    raw = str(filename or "").casefold()

    def chunks(value):
        return tuple((0, int(v)) if v.isdecimal() and len(v) < 20 else (1, v)
                     for v in re.split(r"(\d+)", value) if v)

    try:
        info = anitopy.parse(raw) or {}
    except (ValueError, TypeError, IndexError):
        info = {}
    tagged = parse_tagged_episode(raw, parsed_episode=info.get("episode_number"))
    if tagged is not None:
        title, season, ep = tagged
    else:
        title = str(info.get("anime_title") or raw)
        season, ep = info.get("anime_season"), info.get("episode_number")
    episode = str(ep if ep is not None else "")
    if len(episode) < 40 and re.fullmatch(r"\d+(?:\.\d+)?", episode):
        episode_key = ((0, Decimal(episode)),)
    else:
        episode_key = chunks(episode)
    return chunks(title), chunks(str(season or 1)), episode_key, chunks(raw)
