import copy
from typing import Any
from pymongo.errors import ServerSelectionTimeoutError

from bot import asyncio, batch_lock, bot_id, queue_lock, rss_dict_lock
from bot.config import _bot, conf
import pickle
from .persistence_compat import patch_str_compat

patch_str_compat()

from bot.startup.before import ffmpegdb, filterdb, queuedb, rssdb, userdb

from .bot_utils import list_to_str, sync_to_async
from .local_db_utils import save2db_lcl, save2db_lcl2

# i suck at using database -_-'
# But hey if it works don't touch it
# wanna fix this?
# PRs are welcome

_filter = {"_id": bot_id}

database = conf.DATABASE_URL

_db_write_locks: dict[str, tuple[Any, Any]] = {}
_db_write_seq: dict[str, int] = {}
_db_written_seq: dict[str, int] = {}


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


async def save2db(db="queue", retries=3):
    store = "batches" if db == "batches" else "queue"
    if store != "batches":
        _bot.queue_version = int(getattr(_bot, "queue_version", 0)) + 1
    _next_write_seq(store)
    async with _get_db_write_lock(store):
        target_seq = _db_write_seq.get(store, 0)
        if _db_written_seq.get(store, 0) >= target_seq:
            return
        if db == "batches":
            async with batch_lock:
                snap = copy.deepcopy(_bot.batch_queue)
            meta_snap = None
        else:
            async with queue_lock:
                snap = copy.deepcopy(_bot.queue)
                meta_snap = copy.deepcopy(_bot.queue_meta)
        if not database:
            res = await sync_to_async(save2db_lcl, db, snap, meta_snap)
            _db_written_seq[store] = target_seq
            return res
        data = pickle.dumps(snap)
        _update = {db: data}
        if meta_snap is not None:
            _update["queue_meta"] = pickle.dumps(meta_snap)
        rem = retries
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
        _db_written_seq[store] = target_seq


async def save2db2(data: dict | str = False, db: str = None):
    store = "t_users" if data is False else str(db or "default")
    _next_write_seq(store)
    async with _get_db_write_lock(store):
        target_seq = _db_write_seq.get(store, 0)
        if _db_written_seq.get(store, 0) >= target_seq:
            return
        if data is False:
            snap = list(_bot.temp_users)
            if not database:
                await sync_to_async(save2db_lcl2, db, snap)
                _db_written_seq[store] = target_seq
                return
            tusers = list_to_str(snap)
            serialized = pickle.dumps(tusers)
            _update = {"t_users": serialized}
            await sync_to_async(userdb.update_one, _filter, {"$set": _update}, upsert=True)
            _db_written_seq[store] = target_seq
            return

        if db == "rss":
            async with rss_dict_lock:
                if data is _bot.rss_dict or not isinstance(data, dict):
                    snap = copy.deepcopy(_bot.rss_dict)
                else:
                    snap = copy.deepcopy(data)
        elif isinstance(data, dict):
            snap = copy.deepcopy(data)
        else:
            snap = data

        if not database:
            if db in ("rss", "cus_rename", "history"):
                await sync_to_async(save2db_lcl2, db, snap)
            _db_written_seq[store] = target_seq
            return

        p_data = pickle.dumps(snap)
        _update = {db: p_data}
        if db in ("ffmpeg", "mux_args", "ffmpeg2", "ffmpeg3", "ffmpeg4"):
            await sync_to_async(
                ffmpegdb.update_one, _filter, {"$set": _update}, upsert=True
            )
            _db_written_seq[store] = target_seq
            return
        if db in ("autoname", "cus_rename", "filter", "history", "presets", "window", "settings", "watermark", "failed_jobs", "autorules"):
            await sync_to_async(
                filterdb.update_one, _filter, {"$set": _update}, upsert=True
            )
            _db_written_seq[store] = target_seq
            return
        if db == "rss":
            await sync_to_async(rssdb.update_one, _filter, {"$set": _update}, upsert=True)
            _db_written_seq[store] = target_seq
            return


def schedule_mongo_mirror(data: dict | str, db: str) -> None:
    """Fire-and-forget mirror of local config files (presets/window/settings) to MongoDB when configured."""
    if not database:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return

    async def _run():
        try:
            await save2db2(data, db)
        except Exception:
            pass

    loop.create_task(_run())


async def export_portable_backup() -> dict[str, Any]:
    """Snapshot queue, queue_meta, failed_jobs, presets, autorules, and settings into a versioned UTF-8 dict."""
    from bot.utils.backup_utils import build_backup_payload

    async with queue_lock:
        q_snap = copy.deepcopy(_bot.queue)
        qm_snap = copy.deepcopy(_bot.queue_meta)
        fj_snap = copy.deepcopy(list(getattr(_bot, "failed_jobs", None) or []))
    return build_backup_payload(queue=q_snap, queue_meta=qm_snap, failed_jobs=fj_snap)


async def import_portable_backup(raw_payload: dict[str, Any], *, mode: str = "merge") -> dict[str, Any]:
    """Validate and restore a portable backup payload under `queue_lock` with a single `save2db()` persist."""
    from bot.utils.backup_utils import restore_backup_payload

    return await restore_backup_payload(raw_payload, mode=mode, persist_db=True)
