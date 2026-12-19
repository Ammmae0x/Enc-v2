import base64
import copy
import os
import pickle
import time
from typing import Any

from pymongo.errors import ServerSelectionTimeoutError

from bot import LOGS, asyncio, batch_lock, bot_id, queue_lock, rss_dict_lock
from bot.config import _bot, conf

from .persistence_compat import patch_str_compat

patch_str_compat()

from bot.startup.before import ffmpegdb, filterdb, queuedb, rssdb, userdb

from .bot_utils import list_to_str, sync_to_async
from .local_db_utils import (
    _MAX_MIRROR_THUMB_BYTES,
    DELETED_OVERRIDE_SENTINEL,
    OVERRIDE_STORES,
    clear_local_thumb_deleted,
    save2db_lcl,
    save2db_lcl2,
    save_queue_and_batches_lcl,
)

# i suck at using database -_-'
# But hey if it works don't touch it
# wanna fix this?
# PRs are welcome

_filter = {"_id": bot_id}

database = conf.DATABASE_URL

_db_write_locks: dict[str, tuple[Any, Any]] = {}
_db_write_seq: dict[str, int] = {}
_db_written_seq: dict[str, int] = {}
_pending_write_data: dict[str, tuple[int, Any]] = {}
_PENDING_MIRRORS: set[Any] = set()


def _get_db_write_lock(store: str):
    """Return a per-store asyncio.Lock bound cleanly to the current running event loop."""
    cur_loop = asyncio.get_running_loop()
    entry = _db_write_locks.get(store)
    if entry is None or entry[0] is not cur_loop:
        lock = asyncio.Lock()
        _db_write_locks[store] = (cur_loop, lock)
        return lock
    return entry[1]


def _next_write_seq(store: str) -> int:
    nxt = _db_write_seq.get(store, 0) + 1
    _db_write_seq[store] = nxt
    return nxt


def _pickle_fields(raw_fields: dict) -> dict[str, bytes]:
    """Serialize MongoDB payload values off the asyncio event loop."""
    return {k: pickle.dumps(v) for k, v in raw_fields.items()}


def _queue_snapshot():
    """Runtime message handles own clients, transports and locks. Persist their IDs only."""
    snapshot = {}
    for qid, entry in _bot.queue.items():
        if (isinstance(entry, (tuple, list)) and len(entry) == 3
                and isinstance(entry[1], (tuple, list)) and len(entry[1]) == 2
                and entry[1][1] is not None):
            entry = [entry[0], (entry[1][0], None), entry[2]]
        snapshot[qid] = copy.deepcopy(entry)
    return snapshot


async def _save_local(writer, *args):
    """Keep the store locks until the executor settles, including on cancellation."""
    from .sqlite_state import WriteReceipt

    receipt = WriteReceipt()
    task = asyncio.create_task(sync_to_async(receipt.run, writer, *args))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        result, = await asyncio.gather(task, return_exceptions=True)
        if result is True:
            await asyncio.to_thread(receipt.rollback)
        raise


async def save2db(db="queue", retries=3) -> bool:
    store = "batches" if db == "batches" else "queue"
    if store != "batches":
        _bot.queue_version = int(getattr(_bot, "queue_version", 0)) + 1

    # Capture snapshot BEFORE acquiring _get_db_write_lock(store) so lock order is strictly
    # queue_lock -> batch_lock -> _db_write_lock (preventing self-deadlock and AB/BA inversion).
    if db == "batches":
        if getattr(batch_lock, "owned_by_current_task", lambda: False)():
            snap = copy.deepcopy(_bot.batch_queue)
        else:
            async with batch_lock:
                snap = copy.deepcopy(_bot.batch_queue)
        meta_snap = None
    else:
        if getattr(queue_lock, "owned_by_current_task", lambda: False)():
            snap = _queue_snapshot()
            meta_snap = copy.deepcopy(_bot.queue_meta)
        else:
            async with queue_lock:
                snap = _queue_snapshot()
                meta_snap = copy.deepcopy(_bot.queue_meta)

    my_seq = _next_write_seq(store)
    snap_key = f"save2db:{store}"
    _pending_write_data[snap_key] = (my_seq, (snap, meta_snap))

    def _clear_pending(upto_seq: int) -> None:
        cur = _pending_write_data.get(snap_key)
        if cur is not None and cur[0] <= upto_seq:
            _pending_write_data.pop(snap_key, None)

    async with _get_db_write_lock(store):
        target_seq = _db_write_seq.get(store, 0)
        if _db_written_seq.get(store, 0) >= target_seq:
            _clear_pending(target_seq)
            return True
        pending = _pending_write_data.get(snap_key)
        if pending is not None and pending[0] == target_seq:
            latest_snap, latest_meta = pending[1]
        else:
            latest_snap, latest_meta = snap, meta_snap
        if not database:
            try:
                ok = await _save_local(save2db_lcl, db, latest_snap, latest_meta)
            except BaseException:
                _clear_pending(target_seq)
                raise
            if not ok:
                _clear_pending(target_seq)
                return False
            _db_written_seq[store] = target_seq
            _clear_pending(target_seq)
            return True
        _raw_update = {db: latest_snap}
        if latest_meta is not None:
            _raw_update["queue_meta"] = latest_meta
        try:
            _update = await asyncio.to_thread(_pickle_fields, _raw_update)
            rem = max(1, retries)
            while rem:
                try:
                    await sync_to_async(
                        queuedb.update_one, _filter, {"$set": _update}, upsert=True
                    )
                    break
                except ServerSelectionTimeoutError as e:
                    rem -= 1
                    if not rem:
                        raise e
                    await asyncio.sleep(0.5)
        except BaseException:
            _clear_pending(target_seq)
            raise
        _db_written_seq[store] = target_seq
        _clear_pending(target_seq)
        return True


async def save2db_queue_and_batches(retries=3) -> bool:
    """Persist queue (+ queue_meta) and batches atomically inside one SQLite/MongoDB write."""
    _bot.queue_version = int(getattr(_bot, "queue_version", 0)) + 1

    # Snapshot strictly in queue_lock -> batch_lock -> _db_write_lock("queue") -> _db_write_lock("batches") order.
    q_owned = getattr(queue_lock, "owned_by_current_task", lambda: False)()
    b_owned = getattr(batch_lock, "owned_by_current_task", lambda: False)()
    if b_owned and not q_owned:
        raise RuntimeError(
            "Lock order violation: queue_lock must be acquired before batch_lock"
        )
    if q_owned:
        q_snap = _queue_snapshot()
        meta_snap = copy.deepcopy(_bot.queue_meta)
        if b_owned:
            b_snap = copy.deepcopy(_bot.batch_queue)
        else:
            async with batch_lock:
                b_snap = copy.deepcopy(_bot.batch_queue)
    else:
        async with queue_lock:
            q_snap = _queue_snapshot()
            meta_snap = copy.deepcopy(_bot.queue_meta)
            async with batch_lock:
                b_snap = copy.deepcopy(_bot.batch_queue)

    q_seq = _next_write_seq("queue")
    b_seq = _next_write_seq("batches")
    _pending_write_data["save2db:queue"] = (q_seq, (q_snap, meta_snap))
    _pending_write_data["save2db:batches"] = (b_seq, (b_snap, None))

    def _clear_both(t_q: int, t_b: int) -> None:
        cq = _pending_write_data.get("save2db:queue")
        if cq is not None and cq[0] <= t_q:
            _pending_write_data.pop("save2db:queue", None)
        cb = _pending_write_data.get("save2db:batches")
        if cb is not None and cb[0] <= t_b:
            _pending_write_data.pop("save2db:batches", None)

    async with _get_db_write_lock("queue"), _get_db_write_lock("batches"):
        target_q_seq = _db_write_seq.get("queue", 0)
        target_b_seq = _db_write_seq.get("batches", 0)
        if (
            _db_written_seq.get("queue", 0) >= target_q_seq
            and _db_written_seq.get("batches", 0) >= target_b_seq
        ):
            _clear_both(target_q_seq, target_b_seq)
            return True
        pending_q = _pending_write_data.get("save2db:queue")
        if pending_q is not None and pending_q[0] == target_q_seq:
            latest_q, latest_meta = pending_q[1]
        else:
            latest_q, latest_meta = q_snap, meta_snap
        if latest_meta is None:
            latest_meta = {}
        pending_b = _pending_write_data.get("save2db:batches")
        if pending_b is not None and pending_b[0] == target_b_seq:
            latest_b, _ = pending_b[1]
        else:
            latest_b = b_snap

        if not database:
            try:
                ok = await _save_local(
                    save_queue_and_batches_lcl, latest_q, latest_meta, latest_b
                )
            except BaseException:
                _clear_both(target_q_seq, target_b_seq)
                raise
            if not ok:
                _clear_both(target_q_seq, target_b_seq)
                return False
            _db_written_seq["queue"] = target_q_seq
            _db_written_seq["batches"] = target_b_seq
            _clear_both(target_q_seq, target_b_seq)
            return True

        _raw_update = {
            "queue": latest_q,
            "queue_meta": latest_meta,
            "batches": latest_b,
        }
        try:
            _update = await asyncio.to_thread(_pickle_fields, _raw_update)
            rem = max(1, retries)
            while rem:
                try:
                    await sync_to_async(
                        queuedb.update_one, _filter, {"$set": _update}, upsert=True
                    )
                    break
                except ServerSelectionTimeoutError as e:
                    rem -= 1
                    if not rem:
                        raise e
                    await asyncio.sleep(0.5)
        except BaseException:
            _clear_both(target_q_seq, target_b_seq)
            raise
        _db_written_seq["queue"] = target_q_seq
        _db_written_seq["batches"] = target_b_seq
        _clear_both(target_q_seq, target_b_seq)
        return True


async def save2db2(data: dict | str | None = False, db: str = None, *, users=None) -> bool:
    store = "t_users" if data is False else str(db or "default")
    # Snapshot mutable stores BEFORE acquiring _get_db_write_lock(store) to avoid AB-BA deadlocks.
    if data is False:
        pending_data = list(_bot.temp_users if users is None else users)
    elif db == "rss":
        if getattr(rss_dict_lock, "owned_by_current_task", lambda: False)():
            if data is _bot.rss_dict or not isinstance(data, dict):
                pending_data = copy.deepcopy(_bot.rss_dict)
            else:
                pending_data = copy.deepcopy(data)
        else:
            async with rss_dict_lock:
                if data is _bot.rss_dict or not isinstance(data, dict):
                    pending_data = copy.deepcopy(_bot.rss_dict)
                else:
                    pending_data = copy.deepcopy(data)
    elif data is None and db in OVERRIDE_STORES:
        pending_data = dict(DELETED_OVERRIDE_SENTINEL)
    elif isinstance(data, dict):
        pending_data = copy.deepcopy(data)
    else:
        pending_data = data

    is_t_users = data is False
    my_seq = _next_write_seq(store)
    _pending_write_data[store] = (my_seq, (is_t_users, pending_data))

    def _clear_pending(upto_seq: int) -> None:
        cur = _pending_write_data.get(store)
        if cur is not None and cur[0] <= upto_seq:
            _pending_write_data.pop(store, None)

    # SQLite keeps all FFmpeg overrides in one row.
    lock_name = "overrides" if not database and store in ("ffmpeg", "ffmpeg2", "ffmpeg3", "ffmpeg4") else store
    async with _get_db_write_lock(lock_name):
        latest_seq, payload_pair = _pending_write_data.get(
            store, (my_seq, (is_t_users, pending_data))
        )
        if _db_written_seq.get(store, 0) >= latest_seq:
            _clear_pending(latest_seq)
            return True
        latest_is_t_users, snap = payload_pair
        try:
            if latest_is_t_users:
                if not database:
                    if not await _save_local(save2db_lcl2, db, snap):
                        _clear_pending(latest_seq)
                        return False
                    _db_written_seq[store] = latest_seq
                    _clear_pending(latest_seq)
                    return True
                tusers = list_to_str(snap)
                _update = await asyncio.to_thread(_pickle_fields, {"t_users": tusers})
                await sync_to_async(userdb.update_one, _filter, {"$set": _update}, upsert=True)
                _db_written_seq[store] = latest_seq
                _clear_pending(latest_seq)
                return True

            if not database:
                if db in ("rss", "cus_rename", "history", "thumb", "ffmpeg", "ffmpeg2", "ffmpeg3", "ffmpeg4") and not await _save_local(save2db_lcl2, db, snap):
                    _clear_pending(latest_seq)
                    return False
                _db_written_seq[store] = latest_seq
                _clear_pending(latest_seq)
                return True

            _update = await asyncio.to_thread(_pickle_fields, {db: snap})
            if db in ("ffmpeg", "mux_args", "ffmpeg2", "ffmpeg3", "ffmpeg4"):
                await sync_to_async(
                    ffmpegdb.update_one, _filter, {"$set": _update}, upsert=True
                )
            elif db in ("autoname", "cus_rename", "filter", "history", "presets", "window", "settings", "watermark", "failed_jobs", "quarantine", "autorules", "thumb"):
                await sync_to_async(
                    filterdb.update_one, _filter, {"$set": _update}, upsert=True
                )
            elif db == "rss":
                await sync_to_async(rssdb.update_one, _filter, {"$set": _update}, upsert=True)
            _db_written_seq[store] = latest_seq
            _clear_pending(latest_seq)
            return True
        except BaseException:
            _clear_pending(latest_seq)
            raise


def schedule_mongo_mirror(data: dict | str | None, db: str) -> None:
    """Fire-and-forget mirror of local config files (presets/window/settings/thumb) to MongoDB when configured."""
    if not database:
        return
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return

    async def _run():
        try:
            await save2db2(data, db)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            LOGS.warning(f"[db_utils] Mongo mirror failed for '{db}': {exc}")

    from bot.utils.bot_utils import track_background_task

    task = track_background_task(_run(), name=f"mongo_mirror:{db}")
    _PENDING_MIRRORS.add(task)
    task.add_done_callback(_PENDING_MIRRORS.discard)


async def flush_mongo_mirrors(timeout: float = 1.5) -> None:
    """Await all pending `schedule_mongo_mirror()` tasks on the running loop up to `timeout` seconds."""
    if not _PENDING_MIRRORS:
        return
    try:
        cur_loop = asyncio.get_running_loop()
    except RuntimeError:
        return

    deadline = time.monotonic() + max(0.0, float(timeout))
    while True:
        pending = [
            t
            for t in list(_PENDING_MIRRORS)
            if not t.done() and getattr(t, "get_loop", lambda: None)() is cur_loop
        ]
        if not pending:
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            LOGS.warning(
                f"[db_utils] Timed out waiting for {len(pending)} Mongo mirror task(s) on flush."
            )
            break
        done, not_done = await asyncio.wait(pending, timeout=remaining)
        for task in done:
            if not task.cancelled():
                exc = task.exception()
                if exc is not None:
                    LOGS.warning(f"[db_utils] Mongo mirror task failed during flush: {exc}")
        if not_done:
            LOGS.warning(
                f"[db_utils] Timed out waiting for {len(not_done)} Mongo mirror task(s) on flush."
            )
            break


def save_thumb_store(thumb_path: str = "thumb.jpg") -> bool:
    """Mirror custom `thumb.jpg` (<= 512 KiB) as base64 payload to `filterdb['thumb']`."""
    if not thumb_path or not os.path.isfile(thumb_path):
        return False
    try:
        size = os.path.getsize(thumb_path)
    except OSError:
        return False
    if size <= 0:
        return False
    clear_local_thumb_deleted()
    if size > _MAX_MIRROR_THUMB_BYTES:
        LOGS.warning(
            f"[thumb] Skipping Mongo mirror: {thumb_path} ({size} bytes) exceeds {_MAX_MIRROR_THUMB_BYTES} bytes."
        )
        return False
    try:
        with open(thumb_path, "rb") as fh:
            raw = fh.read()
        if not raw or len(raw) > _MAX_MIRROR_THUMB_BYTES:
            return False
        payload = {"image_b64": base64.b64encode(raw).decode("ascii")}
        schedule_mongo_mirror(payload, "thumb")
        return True
    except Exception as exc:
        LOGS.warning(f"[thumb] Failed mirroring {thumb_path}: {exc}")
        return False


def delete_thumb_store() -> None:
    """Persist explicit deletion sentinel for custom `thumb.jpg` locally and in `filterdb['thumb']`."""
    try:
        save2db_lcl2("thumb", dict(DELETED_OVERRIDE_SENTINEL))
    except Exception as exc:
        LOGS.warning(f"[thumb] Failed persisting local thumb deletion sentinel: {exc}")
    schedule_mongo_mirror(dict(DELETED_OVERRIDE_SENTINEL), "thumb")


async def export_portable_backup() -> dict[str, Any]:
    """Snapshot queue, queue_meta, batch_queue, failed_jobs, presets, autorules, and settings into a versioned UTF-8 dict."""
    from bot.utils.backup_utils import build_backup_payload, sanitize_queue_snapshot

    async with queue_lock:
        q_snap = sanitize_queue_snapshot(_bot.queue)
        qm_snap = copy.deepcopy(_bot.queue_meta)
        fj_snap = copy.deepcopy(list(getattr(_bot, "failed_jobs", None) or []))
    async with batch_lock:
        bq_snap = copy.deepcopy(getattr(_bot, "batch_queue", None) or {})
    return build_backup_payload(
        queue=q_snap,
        queue_meta=qm_snap,
        batch_queue=bq_snap,
        failed_jobs=fj_snap,
    )


async def import_portable_backup(raw_payload: dict[str, Any], *, mode: str = "merge") -> dict[str, Any]:
    """Validate and restore a portable backup payload under `queue_lock` with a single `save2db()` persist."""
    from bot.utils.backup_utils import restore_backup_payload

    return await restore_backup_payload(raw_payload, mode=mode, persist_db=True)
