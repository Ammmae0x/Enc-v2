import base64
import copy
import hashlib
import os
import pickle
import threading
import time
import uuid
from contextlib import AsyncExitStack
from contextvars import ContextVar
from dataclasses import dataclass, field
from weakref import WeakKeyDictionary
from typing import Any

from bson import BSON
from pymongo.errors import ConnectionFailure, DuplicateKeyError, ServerSelectionTimeoutError, WriteConcernError

from bot import LOGS, asyncio, batch_lock, bot_id, queue_lock, rss_dict_lock
from bot.config import _bot, conf

from . import mongo_blob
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
_pending_copy_tasks: dict[str, tuple[int, bool, Any]] = {}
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


def _publish_pending_write(key: str, seq: int, payload: Any) -> None:
    """Publish a pending snapshot only if its sequence strictly advances the current slot."""
    cur = _pending_write_data.get(key)
    if cur is None or seq > cur[0]:
        _pending_write_data[key] = (seq, payload)


def _pickle_fields(raw_fields: dict) -> dict[str, bytes]:
    """Serialize MongoDB payload values off the asyncio event loop."""
    return {k: pickle.dumps(v) for k, v in raw_fields.items()}


_QUEUE_ROOT_FIELDS = ("queue", "queue_meta", "batches")
_QUEUE_ROOT_REVISION = "_enc_queue_revision"
_QUEUE_BSON_LIMIT = 16 * 1024 * 1024
_QUEUE_PROJECTION = dict.fromkeys((*_QUEUE_ROOT_FIELDS, _QUEUE_ROOT_REVISION), 1)


def _queue_root_fingerprint(doc):
    fields = {}
    for name in _QUEUE_PROJECTION:
        if name not in doc:
            continue
        value = doc[name]
        if isinstance(value, bytes):
            digest = hashlib.sha256(b"binary")
            digest.update(value)
        else:
            digest = hashlib.sha256(BSON.encode({"value": value}))
        fields[name] = digest.digest()
    return fields


def _queue_chunk_generations(doc):
    return {
        name: manifest["gen"]
        for name in _QUEUE_ROOT_FIELDS
        if isinstance(manifest := doc.get(name), dict)
        and manifest.get("__enc_v2_blob__") == 1
        and manifest.get("chunked") is True
        and manifest.get("owner_id") == _filter["_id"]
        and isinstance(manifest.get("gen"), str)
    }


def _prune_generations(coll, generations):
    for name, gen in generations.items():
        mongo_blob.prune_chunk_generation(coll, name, gen, owner_id=_filter["_id"])


def _stage_queue_write(coll, fields, seqs):
    doc = coll.find_one(_filter, None) or {}
    if _QUEUE_ROOT_REVISION in doc:
        revision = doc[_QUEUE_ROOT_REVISION]
        if not isinstance(revision, str):
            raise ValueError("Invalid MongoDB queue root revision")
    else:
        revision = {"$exists": False}
    query = {**_filter, _QUEUE_ROOT_REVISION: revision}
    previous = _queue_root_fingerprint(doc)
    update = {_QUEUE_ROOT_REVISION: uuid.uuid4().hex}
    try:
        for name, value in fields.items():
            update[name], _ = mongo_blob.encode_mongo_field(
                coll, name, value, chunk_bytes=mongo_blob.DEFAULT_CHUNK_BYTES,
                owner_id=_filter["_id"],
            )
        projected = {**_filter, **doc, **update}
        if len(BSON.encode(projected)) > _QUEUE_BSON_LIMIT:
            # Include existing fields even when a standalone queue or batch
            # write would otherwise leave them in their legacy representation.
            inline = {}
            for name in _QUEUE_ROOT_FIELDS:
                value = projected.get(name)
                if isinstance(value, bytes):
                    inline[name] = len(value)
                elif (isinstance(value, dict) and value.get("__enc_v2_blob__") == 1
                        and value.get("codec") == "zlib" and value.get("chunked") is False
                        and isinstance(value.get("data"), bytes)):
                    inline[name] = len(value["data"])
            for name in sorted(inline, key=inline.get, reverse=True):
                update[name] = projected[name] = mongo_blob.stage_inline_mongo_field(
                    coll, name, projected[name], owner_id=_filter["_id"],
                )
                if len(BSON.encode(projected)) <= _QUEUE_BSON_LIMIT:
                    break
            else:
                raise ValueError("MongoDB queue root exceeds the BSON document limit")
    except BaseException:
        _prune_generations(coll, _queue_chunk_generations(update))
        raise
    superseded = {
        name: gen for name, gen in _queue_chunk_generations(doc).items() if name in update
    }
    return _QueueWriteReceipt(seqs, update, previous, query, not doc, superseded, [])


async def _prune_queue_chunks(coll, generations) -> bool:
    """Keep the write locks through pruning and report any cancellation."""
    if not generations:
        return False
    task = asyncio.create_task(asyncio.to_thread(_prune_generations, coll, generations))
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        await _settle_local_worker(task)
        return True
    return False


def _plain_queue_scalar(value):
    kind = type(value)
    return value is None or kind is str or kind is int or kind is bool or kind is float or kind is bytes


def _plain_queue_pair(value):
    return (
        type(value) is tuple and len(value) == 2
        and _plain_queue_scalar(value[0]) and _plain_queue_scalar(value[1])
    )


def _plain_queue_row(entry):
    """Fast path only the standard immutable queue row, not legacy structures."""
    if (type(entry) is not list and type(entry) is not tuple) or len(entry) != 3:
        return False
    options = entry[2]
    return (
        type(options) is tuple and len(options) == 5
        and _plain_queue_scalar(options[3])
        and _plain_queue_scalar(entry[0])
        and _plain_queue_pair(entry[1])
        and _plain_queue_scalar(options[0]) and _plain_queue_scalar(options[1])
        and _plain_queue_pair(options[2]) and _plain_queue_pair(options[4])
    )


def _queue_snapshot():
    """Runtime message handles own clients, transports and locks. Persist their IDs only."""
    snapshot = {}
    for qid, entry in _bot.queue.items():
        if (isinstance(entry, (tuple, list)) and len(entry) == 3
                and isinstance(entry[1], (tuple, list)) and len(entry[1]) == 2
                and entry[1][1] is not None):
            entry = [entry[0], (entry[1][0], None), entry[2]]
        # A standard row has an isolated outer list and immutable option tuples.
        # Keep the existing deepcopy for legacy or custom mutable objects.
        if _plain_queue_row(entry):
            snapshot[qid] = entry.copy() if type(entry) is list else entry
        else:
            snapshot[qid] = copy.deepcopy(entry)
    return snapshot


def _queue_meta_snapshot():
    """Copy flat metadata rows cheaply while isolating nested and legacy values."""
    memo = {}
    snapshot = {}
    for qid, row in _bot.queue_meta.items():
        if type(row) is dict and all(_plain_queue_scalar(item) for item in row.values()):
            snapshot[qid] = row.copy()
        else:
            snapshot[qid] = copy.deepcopy(row, memo)
    return snapshot


async def _settle_local_worker(task):
    """Collect a local worker result without handing cancellation to its thread."""
    completion = asyncio.gather(task, return_exceptions=True)
    while not completion.done():
        try:
            await asyncio.shield(completion)
        except asyncio.CancelledError:
            continue
    result, = completion.result()
    return result


_active_local_writes: set[asyncio.Future] = set()


async def wait_for_local_writes():
    loop = asyncio.get_running_loop()
    while active := {done for done in _active_local_writes if done.get_loop() is loop}:
        await asyncio.wait(active)


async def _save_local(writer, *args):
    """Keep the store locks until the executor settles, including on cancellation."""
    from .sqlite_state import WriteReceipt

    receipt = WriteReceipt()
    settled = asyncio.get_running_loop().create_future()
    _active_local_writes.add(settled)
    task = asyncio.create_task(sync_to_async(receipt.run, writer, *args))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        result = await _settle_local_worker(task)
        if result is True:
            if getattr(_bot, "shutting_down", False):
                raise SettledCancellation("committed")
            rollback = asyncio.create_task(asyncio.to_thread(receipt.rollback))
            rollback_result = await _settle_local_worker(rollback)
            if isinstance(rollback_result, BaseException):
                raise rollback_result
        raise
    finally:
        _active_local_writes.discard(settled)
        settled.set_result(None)


def _has_unhydrated_mongo_keys(*keys: str) -> list[str]:
    if not database:
        return []
    from . import local_db_utils

    return [k for k in keys if k and local_db_utils.is_store_unhydrated(k)]


def unhydrated_queue_stores() -> list[str]:
    return _has_unhydrated_mongo_keys("queue", "queue_meta", "batches")


async def save2db(db="queue", retries=3) -> bool:
    store = "batches" if db == "batches" else "queue"
    checked = ("batches",) if store == "batches" else ("queue", "queue_meta")
    blocked = _has_unhydrated_mongo_keys(*checked)
    if blocked:
        LOGS.error(
            "[db_utils] Refusing save2db(%r): unhydrated MongoDB key(s) %s.",
            db,
            blocked,
        )
        return False
    if store != "batches":
        _bot.queue_version = int(getattr(_bot, "queue_version", 0)) + 1

    # A caller holding the state lock may still roll back its mutation. Its
    # snapshot belongs to this write alone: a coalescing writer must not commit it.
    state_lock = batch_lock if store == "batches" else queue_lock
    owned = getattr(state_lock, "owned_by_current_task", lambda: False)()
    snap_key = f"save2db:{store}"

    def capture():
        if store == "batches":
            payload = (copy.deepcopy(_bot.batch_queue), None)
        else:
            payload = (_queue_snapshot(), _queue_meta_snapshot())
        seq = _next_write_seq(store)
        if not owned:
            _publish_pending_write(snap_key, seq, payload)
        return seq, payload

    if owned:
        snapshot = capture()
    else:
        async with state_lock:
            snapshot = capture()

    async with AsyncExitStack() as locks:
        stores = ("queue", "batches") if database else (store,)
        for name in stores:
            await locks.enter_async_context(_get_db_write_lock(name))
        if not await _reconciled(*stores):
            return False
        pending = snapshot if owned else _pending_write_data.get(snap_key, snapshot)
        actual_seq, (latest_snap, latest_meta) = pending
        if _db_written_seq.get(store, 0) >= actual_seq:
            _ack_snapshot(store, actual_seq)
            return True
        if not database:
            if not await _save_local(save2db_lcl, db, latest_snap, latest_meta):
                return False
        else:
            blocked = _has_unhydrated_mongo_keys(*checked)
            if blocked:
                LOGS.error(
                    "[db_utils] Refusing save2db(%r): unhydrated MongoDB key(s) %s.",
                    db,
                    blocked,
                )
                return False
            update = {db: latest_snap}
            if latest_meta is not None:
                update["queue_meta"] = latest_meta
            await _write_mongo_shielded(queuedb, update, retries, seqs={store: actual_seq})
            return True
        _ack_snapshot(store, actual_seq)
        return True


def _ack_snapshot(store, actual_seq):
    _db_written_seq[store] = max(_db_written_seq.get(store, 0), actual_seq)
    key = f"save2db:{store}"
    pending = _pending_write_data.get(key)
    if pending is not None and pending[0] <= actual_seq:
        _pending_write_data.pop(key)


# Store locks protect settlement, including read-back after an ambiguous reply.
# Queue and batch generations share a receipt for a paired atomic update.
@dataclass
class _QueueWriteReceipt:
    seqs: dict
    update: dict
    previous: dict
    query: dict
    upsert: bool
    superseded: dict
    on_commit: list


_unsettled: dict[str, _QueueWriteReceipt] = {}


def queue_write_pending() -> bool:
    return bool(_unsettled)


def after_queue_write_reconciles(callback) -> None:
    """Attach local finalization to the exact ambiguous queue write."""
    receipt = _unsettled.get("queue")
    if receipt is not None:
        receipt.on_commit.append(callback)


async def reconcile_queue_writes() -> None:
    if queue_write_pending():
        async with queue_lock, batch_lock, _get_db_write_lock("queue"), _get_db_write_lock("batches"):
            await _reconciled("queue", "batches")


class QueueWriteUnknown(RuntimeError):
    outcome = "unknown"


class SettledCancellation(asyncio.CancelledError):
    def __init__(self, outcome):
        super().__init__()
        self.outcome = outcome


def _flag_queue_conflict():
    from .local_db_utils import mark_store_unhydrated

    for name in _QUEUE_ROOT_FIELDS:
        mark_store_unhydrated(name)
    for store in ("queue", "batches"):
        _unsettled.pop(store, None)
        _pending_write_data.pop(f"save2db:{store}", None)
    LOGS.error("[db_utils] MongoDB queue root diverged during settlement. Rehydrate before resuming queue writes.")


async def _mongo_update(coll, query, update, *, upsert):
    task = asyncio.create_task(sync_to_async(coll.update_one, query, {"$set": update}, upsert=upsert))
    try:
        return await asyncio.shield(task), False
    except asyncio.CancelledError:
        return await _settle_local_worker(task), True
    except Exception as exc:
        return exc, False


def _mongo_write_outcome(result, *, queue_write=False):
    if isinstance(result, ServerSelectionTimeoutError):
        return "failed"
    if (isinstance(result, (ConnectionFailure, WriteConcernError, OSError, asyncio.CancelledError))
            or getattr(result, "timeout", False) is True
            or getattr(result, "acknowledged", True) is False):
        return "unknown"
    if queue_write and (isinstance(result, DuplicateKeyError) or (
        getattr(result, "matched_count", None) == 0 and getattr(result, "upserted_id", None) is None
    )):
        return "conflict"
    if isinstance(result, BaseException) or result is False:
        return "failed"
    return "committed"


async def _commit_queue_receipt(coll, receipt):
    for key, seq in receipt.seqs.items():
        _ack_snapshot(key, seq)
        _unsettled.pop(key, None)
    cancelled = await _prune_queue_chunks(coll, receipt.superseded)
    for finalize in receipt.on_commit:
        await finalize()
    return cancelled


async def _reconciled(*stores):
    for store in stores:
        receipt = _unsettled.get(store)
        if receipt is None:
            continue
        try:
            doc = await sync_to_async(queuedb.find_one, _filter, _QUEUE_PROJECTION) or {}
        except Exception:
            return False
        actual = _queue_root_fingerprint(doc)
        cancelled = False
        if all(
            name in doc and doc[name] == value
            for name, value in receipt.update.items() if name != _QUEUE_ROOT_REVISION
        ):
            outcome = "committed"
        elif actual == receipt.previous:
            # Reuse the staged chunks. The revision predicate prevents a
            # delayed retry from replacing a snapshot published meanwhile.
            result, cancelled = await _mongo_update(
                queuedb, receipt.query, receipt.update, upsert=receipt.upsert,
            )
            outcome = _mongo_write_outcome(result, queue_write=True)
            if isinstance(result, ServerSelectionTimeoutError):
                outcome = "unknown"
            if outcome in ("unknown", "conflict"):
                if cancelled:
                    raise asyncio.CancelledError
                return False  # Read back again before classifying the write.
        else:
            outcome = "conflict"

        if outcome == "committed":
            if await _commit_queue_receipt(queuedb, receipt) or cancelled:
                raise asyncio.CancelledError
            continue
        live = _queue_chunk_generations(doc)
        staged = {
            name: gen for name, gen in _queue_chunk_generations(receipt.update).items()
            if live.get(name) != gen
        }
        _flag_queue_conflict()
        if await _prune_queue_chunks(queuedb, staged) or cancelled:
            raise asyncio.CancelledError
        return False
    return True


async def _write_mongo_shielded(coll, fields, retries=1, *, seqs=None):
    is_queue_write = seqs is not None
    receipt = None
    if is_queue_write:
        staging = asyncio.create_task(asyncio.to_thread(_stage_queue_write, coll, fields, seqs))
        try:
            receipt = await asyncio.shield(staging)
        except asyncio.CancelledError:
            staged = await _settle_local_worker(staging)
            if isinstance(staged, _QueueWriteReceipt):
                await _prune_queue_chunks(coll, _queue_chunk_generations(staged.update))
            raise
        query, update, upsert = receipt.query, receipt.update, receipt.upsert
    else:
        query, update, upsert = _filter, await asyncio.to_thread(_pickle_fields, fields), True

    for remaining in range(max(1, retries), 0, -1):
        result, cancelled = await _mongo_update(coll, query, update, upsert=upsert)
        if isinstance(result, ServerSelectionTimeoutError) and remaining > 1 and not cancelled:
            try:
                await asyncio.sleep(0.5)
            except asyncio.CancelledError:
                if receipt is not None:
                    await _prune_queue_chunks(coll, _queue_chunk_generations(update))
                raise
            continue
        outcome = _mongo_write_outcome(result, queue_write=is_queue_write)
        if receipt is not None:
            if outcome == "committed":
                cancelled = await _commit_queue_receipt(coll, receipt) or cancelled
            elif outcome == "unknown":
                for key in receipt.seqs:
                    _unsettled[key] = receipt
            else:
                if outcome == "conflict":
                    _flag_queue_conflict()
                    outcome = "failed"
                cancelled = await _prune_queue_chunks(coll, _queue_chunk_generations(update)) or cancelled
        if cancelled:
            raise SettledCancellation(outcome)
        if outcome == "unknown" and receipt is not None:
            raise QueueWriteUnknown("Queue write pending primary reconciliation")
        if isinstance(result, BaseException):
            raise result
        if outcome != "committed":
            raise RuntimeError("MongoDB write was not acknowledged")
        return


async def save2db_queue_and_batches(retries=3) -> bool:
    """Persist queue (+ queue_meta) and batches atomically inside one SQLite/MongoDB write."""
    blocked = unhydrated_queue_stores()
    if blocked:
        LOGS.error(
            "[db_utils] Refusing save2db_queue_and_batches(): unhydrated MongoDB key(s) %s.",
            blocked,
        )
        return False
    _bot.queue_version = int(getattr(_bot, "queue_version", 0)) + 1

    # Snapshot strictly in queue_lock -> batch_lock -> _db_write_lock("queue") -> _db_write_lock("batches") order.
    q_owned = getattr(queue_lock, "owned_by_current_task", lambda: False)()
    b_owned = getattr(batch_lock, "owned_by_current_task", lambda: False)()
    if b_owned and not q_owned:
        raise RuntimeError(
            "Lock order violation: queue_lock must be acquired before batch_lock"
        )
    def capture():
        queue = (_queue_snapshot(), _queue_meta_snapshot())
        batches = (copy.deepcopy(_bot.batch_queue), None)
        q_seq = _next_write_seq("queue")
        b_seq = _next_write_seq("batches")
        if not q_owned:
            _publish_pending_write("save2db:queue", q_seq, queue)
            _publish_pending_write("save2db:batches", b_seq, batches)
        return (q_seq, queue), (b_seq, batches)

    if b_owned:
        q_snapshot, b_snapshot = capture()
    elif q_owned:
        async with batch_lock:
            q_snapshot, b_snapshot = capture()
    else:
        async with queue_lock, batch_lock:
            q_snapshot, b_snapshot = capture()

    async with _get_db_write_lock("queue"), _get_db_write_lock("batches"):
        if not await _reconciled("queue", "batches"):
            return False
        actual_q, (queue, meta) = (
            q_snapshot if q_owned else _pending_write_data.get("save2db:queue", q_snapshot)
        )
        actual_b, (batches, _) = (
            b_snapshot if q_owned else _pending_write_data.get("save2db:batches", b_snapshot)
        )
        # A standalone writer may already have committed one side while we waited.
        write_q = actual_q > _db_written_seq.get("queue", 0)
        write_b = actual_b > _db_written_seq.get("batches", 0)
        if not (write_q or write_b):
            _ack_snapshot("queue", actual_q)
            _ack_snapshot("batches", actual_b)
            return True
        if database:
            target_keys = (*(("queue", "queue_meta") if write_q else ()), *(("batches",) if write_b else ()))
            blocked = _has_unhydrated_mongo_keys(*target_keys)
            if blocked:
                LOGS.error(
                    "[db_utils] Refusing save2db_queue_and_batches(): unhydrated MongoDB key(s) %s.",
                    blocked,
                )
                return False
            fields = {"queue": queue, "queue_meta": meta} if write_q else {}
            if write_b:
                fields["batches"] = batches
            seqs = {"queue": actual_q} if write_q else {}
            if write_b:
                seqs["batches"] = actual_b
            await _write_mongo_shielded(queuedb, fields, retries, seqs=seqs)
            return True
        elif write_q and write_b:
            if not await _save_local(save_queue_and_batches_lcl, queue, meta, batches):
                return False
        elif write_q:
            if not await _save_local(save2db_lcl, "queue", queue, meta):
                return False
        elif not await _save_local(save2db_lcl, "batches", batches, None):
            return False
        if write_q:
            _ack_snapshot("queue", actual_q)
        if write_b:
            _ack_snapshot("batches", actual_b)
        return True


_MAX_MONGO_HISTORY_BYTES = 10 * 1024 * 1024


class _PickleSizeSink:
    """Count pickler output without retaining the serialized history."""

    def __init__(self):
        self.size = 0

    def write(self, data: bytes) -> int:
        self.size += len(data)
        return len(data)


def _pickle_size(value: Any) -> int:
    # Match pickle.dumps (used by _pickle_fields) with the same default
    # protocol. The native pickler retains its memo, not an entire output blob.
    sink = _PickleSizeSink()
    pickle.dump(value, sink)
    return sink.size


def _trim_history_for_mongo(hist: dict[str, Any]) -> dict[str, Any]:
    """Ensure pickled `history` fits safely inside the shared MongoDB `filterdb` document."""
    try:
        size = _pickle_size(hist)
    except Exception:
        return hist
    if size <= _MAX_MONGO_HISTORY_BYTES:
        return hist
    trimmed = dict(hist)
    seen = dict(trimmed.get("seen_unique_ids") or {})
    records = list(trimmed.get("records") or [])
    # First drop bulky caption payloads from delivery receipts in seen_unique_ids.
    for uid, entry in list(seen.items()):
        if isinstance(entry, dict) and isinstance(entry.get("variants"), dict):
            new_vars = {}
            for fp, rec in entry["variants"].items():
                if isinstance(rec, dict) and "caption" in rec:
                    rec_copy = dict(rec)
                    rec_copy.pop("caption", None)
                    new_vars[fp] = rec_copy
                else:
                    new_vars[fp] = rec
            seen[uid] = dict(entry, variants=new_vars)
    trimmed["seen_unique_ids"] = seen
    trimmed["records"] = records
    if _pickle_size(trimmed) <= _MAX_MONGO_HISTORY_BYTES:
        return trimmed
    while len(records) > 200 and _pickle_size(trimmed) > _MAX_MONGO_HISTORY_BYTES:
        cut = max(1, len(records) // 4)
        records = records[cut:]
        trimmed["records"] = records
    while seen and _pickle_size(trimmed) > _MAX_MONGO_HISTORY_BYTES:
        drop_n = max(1, len(seen) // 4)
        for k in list(seen)[:drop_n]:
            seen.pop(k, None)
        trimmed["seen_unique_ids"] = seen
    LOGS.warning(
        "[db_utils] Trimmed encode_history for MongoDB BSON limit (records=%d, seen=%d)",
        len(records),
        len(seen),
    )
    return trimmed


async def save2db2(
    data: dict | str | None = False,
    db: str = None,
    *,
    users=None,
    _pre_snapshotted: bool = False,
) -> bool:
    store = "t_users" if data is False else str(db or "default")
    is_t_users = data is False
    blocked = _has_unhydrated_mongo_keys(store)
    if blocked:
        LOGS.error(
            "[db_utils] Refusing save2db2(%r): unhydrated MongoDB key(s) %s.",
            store,
            blocked,
        )
        return False
    # Snapshot mutable stores and allocate sequence numbers monotonically BEFORE acquiring
    # _get_db_write_lock(store) (and before releasing rss_dict_lock) to avoid AB-BA deadlocks
    # and prevent concurrent deepcopy worker threads from inverting write order.
    if data is False:
        pending_data = list(_bot.temp_users if users is None else users)
        my_seq = _next_write_seq(store)
        _publish_pending_write(store, my_seq, (is_t_users, pending_data))
    elif db == "rss":
        if getattr(rss_dict_lock, "owned_by_current_task", lambda: False)():
            if data is _bot.rss_dict or not isinstance(data, dict):
                pending_data = copy.deepcopy(_bot.rss_dict)
            else:
                pending_data = copy.deepcopy(data)
            my_seq = _next_write_seq(store)
            _publish_pending_write(store, my_seq, (is_t_users, pending_data))
        else:
            async with rss_dict_lock:
                if data is _bot.rss_dict or not isinstance(data, dict):
                    pending_data = copy.deepcopy(_bot.rss_dict)
                else:
                    pending_data = copy.deepcopy(data)
                my_seq = _next_write_seq(store)
                _publish_pending_write(store, my_seq, (is_t_users, pending_data))
    elif data is None and db in OVERRIDE_STORES:
        pending_data = dict(DELETED_OVERRIDE_SENTINEL)
        my_seq = _next_write_seq(store)
        _publish_pending_write(store, my_seq, (is_t_users, pending_data))
    elif isinstance(data, dict):
        my_seq = _next_write_seq(store)
        if _pre_snapshotted:
            pending_data = data
            _publish_pending_write(store, my_seq, (is_t_users, pending_data))
        else:
            copy_task = asyncio.create_task(asyncio.to_thread(copy.deepcopy, data))
            copy_task.add_done_callback(lambda t: None if t.cancelled() else t.exception())
            cur_copy = _pending_copy_tasks.get(store)
            if cur_copy is None or my_seq > cur_copy[0]:
                _pending_copy_tasks[store] = (my_seq, is_t_users, copy_task)
            try:
                pending_data = await asyncio.shield(copy_task)
            except BaseException:
                cur_copy = _pending_copy_tasks.get(store)
                if cur_copy is not None and cur_copy[0] == my_seq:
                    _pending_copy_tasks.pop(store, None)
                raise
            if _db_written_seq.get(store, 0) < my_seq:
                _publish_pending_write(store, my_seq, (is_t_users, pending_data))
    else:
        pending_data = data
        my_seq = _next_write_seq(store)
        _publish_pending_write(store, my_seq, (is_t_users, pending_data))

    def _clear_pending(upto_seq: int) -> None:
        cur = _pending_write_data.get(store)
        if cur is not None and cur[0] <= upto_seq:
            _pending_write_data.pop(store, None)
        cur_copy = _pending_copy_tasks.get(store)
        if cur_copy is not None and cur_copy[0] <= upto_seq:
            _pending_copy_tasks.pop(store, None)

    # SQLite keeps all FFmpeg overrides in one row.
    lock_name = "overrides" if not database and store in ("ffmpeg", "ffmpeg2", "ffmpeg3", "ffmpeg4") else store
    async with _get_db_write_lock(lock_name):
        latest_seq, payload_pair = _pending_write_data.get(
            store, (my_seq, (is_t_users, pending_data))
        )
        while True:
            pc = _pending_copy_tasks.get(store)
            if pc is None or pc[0] <= latest_seq or pc[0] <= _db_written_seq.get(store, 0):
                break
            c_seq, c_is_tu, c_task = pc
            try:
                c_snap = await asyncio.shield(c_task)
            except asyncio.CancelledError:
                raise
            except Exception:
                if _pending_copy_tasks.get(store) is pc:
                    _pending_copy_tasks.pop(store, None)
                break
            _publish_pending_write(store, c_seq, (c_is_tu, c_snap))
            latest_seq, payload_pair = _pending_write_data.get(
                store, (c_seq, (c_is_tu, c_snap))
            )
            if _pending_copy_tasks.get(store) is pc:
                break
        if _db_written_seq.get(store, 0) >= latest_seq:
            _clear_pending(latest_seq)
            return True
        latest_is_t_users, snap = payload_pair
        target_key = "t_users" if latest_is_t_users else db
        blocked = _has_unhydrated_mongo_keys(target_key) if target_key else []
        if blocked:
            LOGS.error(
                "[db_utils] Refusing save2db2(%r): unhydrated MongoDB key(s) %s.",
                target_key,
                blocked,
            )
            _clear_pending(latest_seq)
            return False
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
                await _write_mongo_shielded(userdb, {"t_users": tusers})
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

            if db == "history" and isinstance(snap, dict):
                snap = await asyncio.to_thread(_trim_history_for_mongo, snap)
            if db in ("ffmpeg", "mux_args", "ffmpeg2", "ffmpeg3", "ffmpeg4"):
                await _write_mongo_shielded(ffmpegdb, {db: snap})
            elif db in (
                "autoname",
                "cus_rename",
                "filter",
                "history",
                "presets",
                "window",
                "settings",
                "watermark",
                "failed_jobs",
                "quarantine",
                "autorules",
                "thumb",
                "webhooks",
                "web_sessions",
                "api_keys",
                "alerts_hub",
                "workflows",
                "history_manual_tags",
                "job_timelines",
                "adaptive_calibration",
                "memory_blackbox",
            ):
                await _write_mongo_shielded(filterdb, {db: snap})
            elif db == "rss":
                await _write_mongo_shielded(rssdb, {db: snap})
            _db_written_seq[store] = latest_seq
            _clear_pending(latest_seq)
            return True
        except BaseException:
            _clear_pending(latest_seq)
            raise


_mirror_buffer = ContextVar("mongo_mirror_buffer", default=None)

_mongo_store_seq_lock = threading.Lock()
_mongo_store_seq: dict[str, int] = {}
_mongo_store_latest: dict[str, tuple[int, bytes]] = {}
_mongo_store_written_seq: dict[str, int] = {}
_mongo_store_io_locks: dict[str, threading.Lock] = {}
_scheduled_builtin_mirrors = WeakKeyDictionary()


def _get_mongo_store_io_lock(store_name: str) -> threading.Lock:
    with _mongo_store_seq_lock:
        lock = _mongo_store_io_locks.get(store_name)
        if lock is None:
            lock = threading.Lock()
            _mongo_store_io_locks[store_name] = lock
        return lock


def reserve_mongo_store_seq(stores: dict[str, Any]) -> dict[str, int]:
    """Atomically reserve strictly monotonic sequence numbers and pre-serialized bytes per store.

    Serializes once outside the lock so live dict + deepcopy graph + pickled bytes
    are never held simultaneously. Safe to call while holding `_local_db_lock`.
    """
    prepared = {name: pickle.dumps(value) for name, value in stores.items()}
    seqs: dict[str, int] = {}
    with _mongo_store_seq_lock:
        for name, raw_bytes in prepared.items():
            seq = _mongo_store_seq.get(name, 0) + 1
            _mongo_store_seq[name] = seq
            _mongo_store_latest[name] = (seq, raw_bytes)
            seqs[name] = seq
    del prepared
    return seqs


def is_latest_mongo_store_seq(reserved_seqs: dict[str, int]) -> bool:
    """Return True when every store in `reserved_seqs` is still at its reserved sequence."""
    with _mongo_store_seq_lock:
        return all(_mongo_store_seq.get(name) == seq for name, seq in reserved_seqs.items())


def _flush_single_mongo_store(
    store_name: str,
    min_seq: int,
    *,
    raise_on_error: bool = False,
) -> bool:
    """Persist the newest reserved snapshot for `store_name` to MongoDB in strict monotonic order."""
    if not is_mongo_store_active():
        return False
    io_lock = _get_mongo_store_io_lock(store_name)
    with io_lock:
        with _mongo_store_seq_lock:
            written = _mongo_store_written_seq.get(store_name, 0)
            latest = _mongo_store_latest.get(store_name)
            if latest is None or written >= latest[0]:
                if latest is not None and written >= latest[0]:
                    _mongo_store_latest.pop(store_name, None)
                return written >= min_seq
            target_seq, raw_bytes = latest
        try:
            payload = {store_name: raw_bytes}
            raw_bytes = None
            filterdb.update_one(_filter, {"$set": payload}, upsert=True)
            del payload
        except Exception as exc:  # noqa: BLE001
            LOGS.warning(
                "[db_utils] Direct Mongo mirror failed for %s: %s",
                [store_name],
                exc,
            )
            if raise_on_error:
                raise
            return False
        with _mongo_store_seq_lock:
            new_written = max(_mongo_store_written_seq.get(store_name, 0), target_seq)
            _mongo_store_written_seq[store_name] = new_written
            cur_latest = _mongo_store_latest.get(store_name)
            if cur_latest is not None and cur_latest[0] <= new_written:
                _mongo_store_latest.pop(store_name, None)
        return True


def _schedule_state_store_mirror_task(store_name: str, seq: int) -> None:
    """Schedule a non-blocking monotonic MongoDB mirror on the running event loop."""
    _scheduled_builtin_mirrors.setdefault(asyncio.get_running_loop(), set()).add(store_name)

    async def _run() -> bool:
        try:
            ok = await asyncio.to_thread(
                _flush_single_mongo_store,
                store_name,
                seq,
                raise_on_error=False,
            )
            return ok is not False
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            LOGS.warning(f"[db_utils] Mongo mirror failed for '{store_name}': {exc}")
            return False

    from bot.utils.bot_utils import track_background_task

    task = track_background_task(_run(), name=f"mongo_mirror:{store_name}")
    _PENDING_MIRRORS.add(task)
    task.add_done_callback(_PENDING_MIRRORS.discard)


def is_mongo_store_active() -> bool:
    """Return True when MongoDB persistence is enabled and `filterdb` is available."""
    return bool(database) and filterdb is not None


def read_mongo_store(store_name: str, default: Any = None) -> Any:
    """Read and safely unpickle one Media OS store from MongoDB `filterdb`."""
    if not is_mongo_store_active():
        return default
    from .persistence_compat import safe_pickle_loads

    sentinel = object()
    query = filterdb.find_one(_filter, {store_name: 1})
    raw = query.get(store_name) if isinstance(query, dict) else None
    if not raw:
        return default
    val = safe_pickle_loads(raw, default=sentinel)
    if val is sentinel:
        raise ValueError(f"Failed to deserialize MongoDB store {store_name!r}")
    return val


def mirror_state_stores(
    stores: dict[str, Any],
    *,
    raise_on_error: bool = False,
    _seqs: dict[str, int] | None = None,
) -> bool:
    """Mirror Media OS / web state stores to MongoDB `filterdb` in strict monotonic per-store order."""
    if not stores or not is_mongo_store_active():
        return False
    buffer = _mirror_buffer.get()
    if buffer is not None:
        for name, value in stores.items():
            buffer.append((copy.deepcopy(value), name))
        return True
    seqs = _seqs if _seqs is not None else reserve_mongo_store_seq(stores)
    try:
        asyncio.get_running_loop()
        on_event_loop = True
    except RuntimeError:
        on_event_loop = False
    if on_event_loop:
        for name in sorted(seqs):
            _schedule_state_store_mirror_task(name, seqs[name])
        return True
    all_ok = True
    for name in sorted(seqs):
        if not _flush_single_mongo_store(name, seqs[name], raise_on_error=raise_on_error):
            all_ok = False
    return all_ok


def buffered_config_write(buffer, operation, *args, **kwargs):
    """Collect mirror requests in this worker only until the transaction commits."""
    token = _mirror_buffer.set(buffer)
    try:
        return operation(*args, **kwargs)
    finally:
        _mirror_buffer.reset(token)


def schedule_mongo_mirror(data: dict | str | None, db: str) -> int | None:
    """Schedule a coalesced MongoDB mirror for local config stores and return its generation when scheduled."""
    if not database:
        return None
    blocked = _has_unhydrated_mongo_keys(db)
    if blocked:
        LOGS.error(
            "[db_utils] Refusing schedule_mongo_mirror(%r): unhydrated MongoDB key(s) %s.",
            db,
            blocked,
        )
        return None
    buffer = _mirror_buffer.get()
    if buffer is not None:
        buffer.append((copy.deepcopy(data), db))
        return None
    try:
        cur_loop = asyncio.get_running_loop()
    except RuntimeError:
        return None

    from .sqlite_state import BUILTIN_STORES

    if db in BUILTIN_STORES and filterdb is not None:
        seqs = reserve_mongo_store_seq({db: data})
        _schedule_state_store_mirror_task(db, seqs[db])
        return seqs[db]

    states = _mirror_states.setdefault(cur_loop, {})
    state = states.setdefault(db, _MirrorState())
    state.generation += 1
    state.payload = copy.deepcopy(data)
    if state.task is None or state.task.done():
        _start_mirror(db, state)
    return state.generation


@dataclass
class _MirrorState:
    generation: int = 0
    acknowledged: int = 0
    payload: Any = None
    task: Any = None
    waiters: set[Any] = field(default_factory=set)


_mirror_states = WeakKeyDictionary()


def _wake_mirror_waiters(state: _MirrorState) -> None:
    if not state.waiters:
        return
    for waiter in list(state.waiters):
        if not waiter.done():
            waiter.set_result(None)
    state.waiters.clear()


def _start_mirror(db, state):
    async def write_latest():
        while state.acknowledged < state.generation:
            target, payload = state.generation, state.payload
            try:
                ok = await save2db2(payload, db) is not False
            except Exception as exc:
                LOGS.warning(f"Mongo mirror failed for '{db}': {type(exc).__name__}")
                ok = False
            if ok:
                state.acknowledged = target
                _wake_mirror_waiters(state)
            elif target == state.generation:
                _wake_mirror_waiters(state)
                return False
        state.payload = None
        return True

    from bot.utils.bot_utils import track_background_task

    task = track_background_task(write_latest(), name=f"mongo_mirror:{db}")
    state.task = task
    _PENDING_MIRRORS.add(task)

    def done(finished):
        _PENDING_MIRRORS.discard(finished)
        if state.task is finished:
            state.task = None
        _wake_mirror_waiters(state)

    task.add_done_callback(done)


def rollback_mongo_mirror(db: str, expected_gen: int | None, prior_payload: str) -> int | None:
    """Compensate a rolled-back config mutation without cancelling or recycling generations.

    The in-flight Mongo write may already have committed despite a timeout.
    Queue the previous durable payload as a new generation; the existing
    worker serializes it after the in-flight write.
    """
    if type(expected_gen) is not int or expected_gen <= 0:
        return None
    try:
        cur_loop = asyncio.get_running_loop()
    except RuntimeError:
        return None
    state = _mirror_states.get(cur_loop, {}).get(db)
    if state is None or state.generation != expected_gen:
        return None
    return schedule_mongo_mirror(prior_payload, db)


def mongo_mirror_status(db):
    if not database:
        return "local"
    if _has_unhydrated_mongo_keys(db):
        return "pending"
    state = _mirror_states.get(asyncio.get_running_loop(), {}).get(db)
    return "pending" if state and state.acknowledged < state.generation else "acknowledged"


def mongo_mirror_generation_is_current_ack(db, generation):
    """Require the exact acknowledged compensation, not a newer payload."""
    if not database or _has_unhydrated_mongo_keys(db):
        return False
    if type(generation) is not int or generation <= 0:
        return False
    state = _mirror_states.get(asyncio.get_running_loop(), {}).get(db)
    return bool(state and state.generation == state.acknowledged == generation)


async def await_mongo_mirror_ack(
    db: str,
    generation: int,
    *,
    timeout: float = 10.0,
) -> bool:
    """Await acknowledgement of a specific scheduled config-mirror generation without flushing unrelated stores or cancelling shared mirror tasks."""
    if not database:
        return True
    if _has_unhydrated_mongo_keys(db):
        return False
    if type(generation) is not int or generation <= 0:
        return False
    cur_loop = asyncio.get_running_loop()
    state = _mirror_states.get(cur_loop, {}).get(db)
    if state is None:
        return False
    if state.acknowledged >= generation:
        return True
    deadline = time.monotonic() + max(0.0, float(timeout))
    while state.acknowledged < generation:
        task = state.task
        if task is None or task.done():
            return state.acknowledged >= generation
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return state.acknowledged >= generation
        waiter = cur_loop.create_future()
        state.waiters.add(waiter)
        try:
            done, _ = await asyncio.wait({waiter}, timeout=remaining)
            if not done:
                return state.acknowledged >= generation
        finally:
            state.waiters.discard(waiter)
    return True


async def await_mongo_mirror_acks(
    generations: dict[str, int],
    *,
    timeout: float = 10.0,
) -> tuple[bool, list[str]]:
    """Await specific scheduled mirror generations concurrently within one bounded deadline."""
    if not generations or not database:
        return True, []
    tasks = {
        store: asyncio.create_task(await_mongo_mirror_ack(store, gen, timeout=timeout))
        for store, gen in generations.items()
    }
    failed: list[str] = []
    try:
        pending = set(tasks.values())
        while pending:
            done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            for finished in done:
                store = next(k for k, t in tasks.items() if t is finished)
                if not finished.result():
                    failed.append(store)
            if failed and pending:
                for other in pending:
                    other.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
                break
        return (not failed), failed
    except BaseException:
        for task in tasks.values():
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks.values(), return_exceptions=True)
        raise


async def flush_mongo_mirrors(timeout: float = 1.5) -> bool:
    """Await all pending `schedule_mongo_mirror()` tasks on the running loop up to `timeout` seconds.

    Returns True only when all pending mirror tasks completed cleanly without failure or timeout.
    """
    cur_loop = asyncio.get_running_loop()
    states = _mirror_states.get(cur_loop, {})
    # Retry failures already present when the flush started.
    if timeout > 0:
        for db, state in states.items():
            if state.acknowledged < state.generation and (state.task is None or state.task.done()):
                _start_mirror(db, state)
        with _mongo_store_seq_lock:
            outstanding = {key: seq for key, (seq, _) in _mongo_store_latest.items()
                           if key in _scheduled_builtin_mirrors.get(cur_loop, ())
                           and _mongo_store_written_seq.get(key, 0) < seq}
        if is_mongo_store_active():
            for key, seq in outstanding.items():
                if not any(t.get_loop() is cur_loop and not t.done() and
                           t.get_name() == f"mongo_mirror:{key}" for t in _PENDING_MIRRORS):
                    _schedule_state_store_mirror_task(key, seq)

    all_ok = True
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
            all_ok = False
            break
        done, not_done = await asyncio.wait(pending, timeout=remaining)
        for task in done:
            if task.cancelled():
                all_ok = False
                continue
            exc = task.exception()
            if exc is not None:
                LOGS.warning(f"[db_utils] Mongo mirror task failed during flush: {exc}")
                all_ok = False
            elif task.result() is False:
                all_ok = False
        if not_done:
            LOGS.warning(
                f"[db_utils] Timed out waiting for {len(not_done)} Mongo mirror task(s) on flush."
            )
            all_ok = False
            break
    with _mongo_store_seq_lock:
        builtin_dirty = is_mongo_store_active() and any(
            key in _scheduled_builtin_mirrors.get(cur_loop, ())
            and _mongo_store_written_seq.get(key, 0) < seq
            for key, (seq, _) in _mongo_store_latest.items()
        )
    return all_ok and not builtin_dirty and all(
        state.acknowledged >= state.generation for state in states.values()
    )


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
        from bot.utils.file_io import read_size_limited_file

        # The image can change after getsize(); cap the actual read too.
        raw = read_size_limited_file(thumb_path, _MAX_MIRROR_THUMB_BYTES, size)
        if not raw or len(raw) > _MAX_MIRROR_THUMB_BYTES:
            return False
        payload = {"image_b64": base64.b64encode(raw).decode("ascii")}
        schedule_mongo_mirror(payload, "thumb")
        return True
    except Exception as exc:
        LOGS.warning(f"[thumb] Failed mirroring {thumb_path}: {exc}")
        return False


def delete_thumb_store() -> bool:
    """Persist explicit deletion sentinel for custom `thumb.jpg` locally and in `filterdb['thumb']`."""
    try:
        res = save2db_lcl2("thumb", dict(DELETED_OVERRIDE_SENTINEL))
    except Exception as exc:
        LOGS.warning(f"[thumb] Failed persisting local thumb deletion sentinel: {exc}")
        return False
    if res is False:
        LOGS.warning("[thumb] Local thumb deletion sentinel returned False; skipping Mongo mirror.")
        return False
    schedule_mongo_mirror(dict(DELETED_OVERRIDE_SENTINEL), "thumb")
    return True


async def export_portable_backup() -> dict[str, Any]:
    """Snapshot queue, queue_meta, batch_queue, failed_jobs, presets, autorules, and settings into a versioned UTF-8 dict."""
    from bot.utils.backup_utils import build_backup_payload, sanitize_queue_snapshot
    from bot.utils.file_io import file_io

    async with queue_lock, batch_lock:
        # The builder still reads the snapshot's owned subtitle files.
        # Cancellation must not release state locks before the reader ends.
        return await file_io(
            build_backup_payload,
            queue=sanitize_queue_snapshot(_bot.queue),
            queue_meta=_queue_meta_snapshot(),
            batch_queue=copy.deepcopy(getattr(_bot, "batch_queue", None) or {}),
            failed_jobs=copy.deepcopy(list(getattr(_bot, "failed_jobs", None) or [])),
        )


async def import_portable_backup(raw_payload: dict[str, Any], *, mode: str = "merge", confirm_empty=False) -> dict[str, Any]:
    """Validate and restore a portable backup payload under `queue_lock` with a single `save2db()` persist."""
    from bot.utils.backup_utils import restore_backup_payload

    return await restore_backup_payload(raw_payload, mode=mode, persist_db=True, confirm_empty=confirm_empty)
