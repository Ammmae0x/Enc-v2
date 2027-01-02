import atexit
import base64
import os
import pickle
import threading
import uuid
from pathlib import Path

from bot import (
    LOGS,
    _bot,
    local_cdb,
    local_hdb,
    local_qdb,
    local_qdb2,
    local_qmdb,
    local_rdb,
    local_tdb,
    local_udb,
    thumb,
)

from .bot_utils import list_to_str
from .os_utils import file_exists
from .persistence_compat import (
    normalize_batch_queue_dict,
    normalize_queue_dict,
    normalize_queue_meta_dict,
    safe_pickle_load,
)
from .sqlite_state import BUILTIN_STORES, State

DELETED_OVERRIDE_SENTINEL: dict[str, bool] = {"__enc_deleted__": True}
OVERRIDE_STORES = frozenset(
    {
        "cus_rename",
        "ffmpeg",
        "ffmpeg2",
        "ffmpeg3",
        "ffmpeg4",
        "mux_args",
        "filter",
        "autoname",
        "thumb",
    }
)
_BUILTIN_STORE_SET = frozenset(BUILTIN_STORES)
NON_BUILTIN_MONGO_STORES = frozenset(
    {
        "batches",
        "queue",
        "queue_meta",
        "t_users",
        "autoname",
        "cus_rename",
        "ffmpeg",
        "ffmpeg2",
        "ffmpeg3",
        "ffmpeg4",
        "filter",
        "mux_args",
        "rss",
        "history",
        "presets",
        "window",
        "settings",
        "watermark",
        "failed_jobs",
        "quarantine",
        "autorules",
        "thumb",
    }
)
_MAX_MIRROR_THUMB_BYTES = 512 * 1024
_UNSET = object()

_local_db_lock = threading.RLock()  # restore checks local thumbnail state recursively
_local_db_file_locks: dict[str, threading.RLock] = {}


_state = None
_sqlite_closed = False
_unhydrated_mongo_stores: set[str] = set()
_unhydrated_mongo_keys: set[str] = set()


def snapshot_paths():
    return dict(
        queue=local_qdb,
        batches=local_qdb2,
        queue_meta=local_qmdb,
        users=local_udb,
        rss=local_rdb,
        history=local_hdb,
        cus_rename=local_cdb,
        thumb=local_tdb,
    )


def init_local_db(path=None):
    global _state, _sqlite_closed
    with _local_db_lock:
        if _state is None:
            target = path or Path(local_qdb).with_name("bot_state.sqlite3")
            try:
                _state = State(
                    target,
                    snapshot_paths()
                    | {"overrides": Path(target).with_name(".overrides.pkl")},
                )
                _sqlite_closed = False
            except Exception:
                LOGS.exception(
                    "Cannot initialize %s. Check disk space and restore damaged state before restarting.",
                    target,
                )
                raise
    return _state


@atexit.register
def close_local_db():
    global _state, _sqlite_closed
    with _local_db_lock:
        _unhydrated_mongo_stores.clear()
        _unhydrated_mongo_keys.clear()
        if _state is not None:
            _state.close()
            _state = None
            _sqlite_closed = True


def _get_state_status():
    with _local_db_lock:
        return _state, _sqlite_closed


def mark_store_unhydrated(name: str) -> None:
    """Record that a built-in store or legacy MongoDB key failed startup hydration."""
    if name in _BUILTIN_STORE_SET:
        with _local_db_lock:
            _unhydrated_mongo_stores.add(name)
    elif name in NON_BUILTIN_MONGO_STORES:
        with _local_db_lock:
            _unhydrated_mongo_keys.add(name)


def mark_store_hydrated(name: str) -> None:
    """Clear any pending unhydrated-from-MongoDB mark for a store or legacy key."""
    if name in _BUILTIN_STORE_SET:
        with _local_db_lock:
            _unhydrated_mongo_stores.discard(name)
    elif name in NON_BUILTIN_MONGO_STORES:
        with _local_db_lock:
            _unhydrated_mongo_keys.discard(name)


def is_store_unhydrated(name: str) -> bool:
    """Return True when a built-in store or legacy MongoDB key has an unresolved hydration failure."""
    if name in _BUILTIN_STORE_SET:
        with _local_db_lock:
            return name in _unhydrated_mongo_stores
    if name in NON_BUILTIN_MONGO_STORES:
        with _local_db_lock:
            return name in _unhydrated_mongo_keys
    return False


def read_store(name: str, default=None):
    """Read a state store from local SQLite WAL, falling back to MongoDB filterdb when active.

    Persistence contract:
      1. Startup Hydrate: `bot/__main__.py` initializes local SQLite WAL; when
         `DATABASE_URL` is configured, `bot/startup/before.py` hydrates all 8
         `BUILTIN_STORES` from MongoDB `filterdb` into SQLite.
      2. Runtime Read: reads come from local SQLite WAL (or MongoDB fallback
         when local SQLite is not yet initialized). If a built-in store failed
         startup hydration (`_unhydrated_mongo_stores`), `read_store()` retries
         MongoDB outside `_local_db_lock`, persists hydrated state to SQLite,
         and propagates any transient backend error so callers never mistake a
         failed read for an empty store.
    """
    state, closed = _get_state_status()
    if state is not None:
        if is_store_unhydrated(name):
            from . import db_utils

            if not db_utils.is_mongo_store_active():
                raise RuntimeError(
                    f"MongoDB store {name!r} is unavailable for hydration"
                )
            hydrated = db_utils.read_mongo_store(name, _UNSET)
            with _local_db_lock:
                cur, _ = _get_state_status()
                if cur is None:
                    raise RuntimeError(
                        f"Local SQLite DB closed during hydration of {name!r}"
                    )
                if hydrated is not _UNSET:
                    cur.write(**{name: hydrated})
                    _unhydrated_mongo_stores.discard(name)
                    return hydrated
                _unhydrated_mongo_stores.discard(name)
                return cur.read(name, default)
        return state.read(name, default)
    if closed or name not in _BUILTIN_STORE_SET:
        return default
    from . import db_utils

    if db_utils.is_mongo_store_active():
        return db_utils.read_mongo_store(name, default)
    return default


def _commit(**stores):
    """Atomically commit stores to local SQLite WAL and mirror built-in stores to MongoDB in monotonic order.

    Persistence contract:
      3. Atomic Local Write: `_local_db_lock` serializes SQLite WAL commits and
         atomically reserves per-store monotonic MongoDB mirror sequence numbers
         (in-memory only, zero network I/O while holding `_local_db_lock`).
         Refuses to write any built-in store still marked unhydrated from
         MongoDB so an empty local table can never overwrite remote data.
      4. Monotonic Ordered Mirror: MongoDB `filterdb` mirrors execute outside
         `_local_db_lock` under per-store I/O locks so stale snapshots can never
         overwrite newer writes. In Mongo mode, mirror failure propagates as
         `False` rather than silently reporting success.
    """
    state, closed = _get_state_status()
    builtin_updates = {k: v for k, v in stores.items() if k in _BUILTIN_STORE_SET}
    if state is None:
        if closed:
            LOGS.error(
                "Refusing to commit %s after local SQLite DB was closed.", list(stores)
            )
            return False
        if builtin_updates:
            with _local_db_lock:
                blocked = [k for k in builtin_updates if k in _unhydrated_mongo_stores]
            if blocked:
                LOGS.error(
                    "Refusing to commit unhydrated MongoDB store(s) %s before hydration succeeds.",
                    blocked,
                )
                return False
        if builtin_updates and len(builtin_updates) == len(stores):
            try:
                from . import db_utils

                if db_utils.is_mongo_store_active():
                    return bool(
                        db_utils.mirror_state_stores(
                            builtin_updates, raise_on_error=False
                        )
                    )
            except Exception:
                LOGS.exception(
                    "Cannot commit %s to MongoDB store.", list(stores)
                )
        return False
    from .sqlite_state import WriteReceipt, _receipt as _active_receipt_var

    receipt = WriteReceipt() if _active_receipt_var.get() is None else None
    reserved_seqs = None
    try:
        with _local_db_lock:
            cur = _state
            if cur is None:
                return False
            if builtin_updates:
                blocked = [k for k in builtin_updates if k in _unhydrated_mongo_stores]
                if blocked:
                    LOGS.error(
                        "Refusing to commit unhydrated MongoDB store(s) %s before hydration succeeds.",
                        blocked,
                    )
                    return False
            if receipt is not None:
                receipt.run(lambda: cur.write(**stores))
            else:
                cur.write(**stores)
            if builtin_updates:
                from . import db_utils

                if db_utils.is_mongo_store_active():
                    reserved_seqs = db_utils.reserve_mongo_store_seq(builtin_updates)
    except Exception:
        LOGS.exception(
            "Cannot commit %s. Check disk space and database integrity.", list(stores)
        )
        return False
    if reserved_seqs:
        def _rollback_if_latest(db_mod) -> None:
            if receipt is None:
                return
            try:
                with _local_db_lock:
                    if _state is not None and db_mod.is_latest_mongo_store_seq(reserved_seqs):
                        receipt.rollback()
            except Exception:  # noqa: BLE001
                LOGS.exception(
                    "[local_db] Failed rolling back SQLite commit for %s.",
                    list(builtin_updates),
                )

        try:
            from . import db_utils

            if db_utils.is_mongo_store_active():
                if not db_utils.mirror_state_stores(
                    builtin_updates,
                    raise_on_error=True,
                    _seqs=reserved_seqs,
                ):
                    _rollback_if_latest(db_utils)
                    LOGS.warning(
                        "[local_db] Failed mirroring %s to MongoDB.",
                        list(builtin_updates),
                    )
                    return False
        except Exception as exc:  # noqa: BLE001
            if db_utils._mongo_write_outcome(exc) == "unknown":
                LOGS.warning(
                    "[local_db] Ambiguous MongoDB mirror outcome for %s (%s); retaining local SQLite commit.",
                    list(builtin_updates),
                    exc,
                )
            else:
                _rollback_if_latest(db_utils)
                LOGS.warning(
                    "[local_db] Failed mirroring %s to MongoDB: %s",
                    list(builtin_updates),
                    exc,
                )
            return False
    return True


def _restore_state():
    import bot

    from .bot_utils import atomic_write_text

    for store, attr in (
        ("queue", "queue"),
        ("batches", "batch_queue"),
        ("queue_meta", "queue_meta"),
        ("rss", "rss_dict"),
        ("history", "encode_history"),
    ):
        data = _state.read(store, _UNSET)
        if data is _UNSET:
            continue
        target = getattr(_bot, attr)
        target.clear()
        target.update(data)
    users = _state.read("users", [])
    for uid in users.split() if isinstance(users, str) else users:
        if str(uid) not in _bot.temp_users:
            _bot.temp_users.append(str(uid))
    rename = _state.read("cus_rename", _UNSET)
    if rename is not _UNSET:
        _bot.custom_rename = (
            None
            if rename is None or is_deleted_override_sentinel(rename)
            else rename.strip()
        )
    for key, value in _state.read("overrides", {}).items():
        target = Path(
            dict(
                ffmpeg=bot.ffmpeg_file,
                ffmpeg2=bot.ffmpeg_file2,
                ffmpeg3=bot.ffmpeg_file3,
                ffmpeg4=bot.ffmpeg_file4,
            )[key]
        )
        if is_deleted_override_sentinel(value):
            target.unlink(missing_ok=True)
        else:
            atomic_write_text(str(target), value.rstrip() + "\n")
    if is_local_thumb_deleted() and thumb:
        Path(thumb).unlink(missing_ok=True)


def is_deleted_override_sentinel(value) -> bool:
    """Return True when `value` is the explicit persistent deletion sentinel."""
    return isinstance(value, dict) and value.get("__enc_deleted__") is True


def is_local_thumb_deleted(path: str | None = None) -> bool:
    """Return True when local persistence recorded an explicit thumbnail deletion sentinel."""
    if path is None:
        with _local_db_lock:
            cur = _state
            closed = _sqlite_closed
            if cur is not None:
                value = cur.read("thumb", False)
                return value is None or is_deleted_override_sentinel(value)
        if closed:
            return False
    target = local_tdb if path is None else path
    if not target or not file_exists(target):
        return False
    try:
        with open(target, "rb") as file:
            val = safe_pickle_load(file, default=_UNSET)
        return is_deleted_override_sentinel(val) or val is None
    except Exception as exc:
        LOGS.error(f"[local_db] Corrupted or unreadable {target}: {exc}")
        return False


def clear_local_thumb_deleted(path: str | None = None) -> bool:
    """Remove local thumbnail deletion sentinel marker when a custom thumbnail is saved/restored."""
    if path is None:
        cur, closed = _get_state_status()
        if cur is not None:
            return _commit(thumb=False)
        if closed:
            return False
    target = local_tdb if path is None else path
    if not target:
        return True
    with _get_file_lock(target):
        if os.path.exists(target):
            try:
                os.remove(target)
            except OSError as exc:
                LOGS.warning(f"[local_db] Failed clearing {target}: {exc}")
                return False
    return True


def restore_thumb_from_payload(payload, thumb_path: str = "thumb.jpg") -> bool:
    """Atomically restore `thumb.jpg` from a mirrored base64 dict/string/bytes payload (<= 512 KiB)."""
    if not thumb_path or is_deleted_override_sentinel(payload) or payload is None:
        return False
    raw_bytes = None
    try:
        if isinstance(payload, dict):
            b64 = payload.get("image_b64")
            if isinstance(b64, str) and b64.strip():
                raw_bytes = base64.b64decode(b64.strip().encode("ascii"), validate=True)
        elif isinstance(payload, str) and payload.strip():
            raw_bytes = base64.b64decode(payload.strip().encode("ascii"), validate=True)
        elif isinstance(payload, (bytes, bytearray, memoryview)):
            raw_bytes = bytes(payload)
    except Exception as exc:
        LOGS.warning(f"[thumb] Invalid mirrored thumbnail payload: {exc}")
        return False
    if not raw_bytes or len(raw_bytes) > _MAX_MIRROR_THUMB_BYTES:
        return False

    tmp_path = f"{thumb_path}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
    try:
        parent = os.path.dirname(thumb_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with _get_file_lock(thumb_path):
            with open(tmp_path, "wb") as fh:
                fh.write(raw_bytes)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, thumb_path)
        if not clear_local_thumb_deleted():
            LOGS.warning(f"[thumb] Restored {thumb_path} but failed clearing deletion sentinel.")
            return False
        return True
    except Exception as exc:
        LOGS.warning(f"[thumb] Failed restoring {thumb_path}: {exc}")
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        return False


def _get_file_lock(filepath: str) -> threading.RLock:
    norm = os.path.abspath(filepath)
    with _local_db_lock:
        lock = _local_db_file_locks.get(norm)
        if lock is None:
            lock = threading.RLock()
            _local_db_file_locks[norm] = lock
        return lock


def _atomic_pickle_dump(obj, filepath) -> bool:
    tmp_path = f"{filepath}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
    with _get_file_lock(filepath):
        try:
            payload = pickle.dumps(obj)
            with Path(tmp_path).open("xb") as file:
                file.write(payload)
                file.flush()
                os.fsync(file.fileno())
            os.replace(tmp_path, filepath)
        except Exception as e:
            LOGS.error(f"[local_db] Failed to save {filepath} atomically: {e}")
            if os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
            return False
    return True


def load_local_db():
    cur, closed = _get_state_status()
    if cur is not None:
        with _local_db_lock:
            if _state is not None:
                return _restore_state()
    if closed:
        LOGS.error("[local_db] Refusing legacy .pkl load after SQLite DB was closed.")
        return
    if file_exists(local_qdb):
        try:
            with open(local_qdb, "rb") as file:
                local_queue = safe_pickle_load(file)
            if isinstance(local_queue, dict):
                norm_queue = normalize_queue_dict(local_queue)
                _bot.queue.update(norm_queue)
        except Exception as e:
            LOGS.error(f"[local_db] Corrupted or unreadable {local_qdb}: {e}")

    if file_exists(local_qdb2):
        try:
            with open(local_qdb2, "rb") as file:
                local_queue = safe_pickle_load(file)
            if isinstance(local_queue, dict):
                norm_batch = normalize_batch_queue_dict(local_queue)
                _bot.batch_queue.update(norm_batch)
        except Exception as e:
            LOGS.error(f"[local_db] Corrupted or unreadable {local_qdb2}: {e}")

    if file_exists(local_qmdb):
        try:
            with open(local_qmdb, "rb") as file:
                local_qmeta = safe_pickle_load(file)
            if isinstance(local_qmeta, dict):
                norm_qmeta = normalize_queue_meta_dict(local_qmeta)
                _bot.queue_meta.update(norm_qmeta)
        except Exception as e:
            LOGS.error(f"[local_db] Corrupted or unreadable {local_qmdb}: {e}")

    if file_exists(local_rdb):
        try:
            with open(local_rdb, "rb") as file:
                local_dict = safe_pickle_load(file)
            if isinstance(local_dict, dict):
                _bot.rss_dict.update(local_dict)
        except Exception as e:
            LOGS.error(f"[local_db] Corrupted or unreadable {local_rdb}: {e}")

    if file_exists(local_udb):
        try:
            with open(local_udb, "rb") as file:
                local_users = safe_pickle_load(file)
            if isinstance(local_users, str):
                for user in local_users.split():
                    if user not in _bot.temp_users:
                        _bot.temp_users.append(user)
            elif isinstance(local_users, (list, tuple, set)):
                for user in local_users:
                    u_str = str(user)
                    if u_str not in _bot.temp_users:
                        _bot.temp_users.append(u_str)
        except Exception as e:
            LOGS.error(f"[local_db] Corrupted or unreadable {local_udb}: {e}")

    if file_exists(local_cdb):
        try:
            with open(local_cdb, "rb") as file:
                local_format = safe_pickle_load(file, default=_UNSET)
            if local_format is _UNSET:
                pass
            elif is_deleted_override_sentinel(local_format) or local_format is None:
                _bot.custom_rename = None
            else:
                _bot.custom_rename = (
                    str(local_format).strip()
                    if not isinstance(local_format, str)
                    else local_format.strip()
                )
        except Exception as e:
            LOGS.error(f"[local_db] Corrupted or unreadable {local_cdb}: {e}")

    if file_exists(local_hdb):
        try:
            with open(local_hdb, "rb") as file:
                local_hist = safe_pickle_load(file)
            if isinstance(local_hist, dict):
                _bot.encode_history.update(local_hist)
        except Exception as e:
            LOGS.error(f"[local_db] Corrupted or unreadable {local_hdb}: {e}")

    if is_local_thumb_deleted():
        if isinstance(thumb, str) and thumb and file_exists(thumb):
            try:
                os.remove(thumb)
            except OSError as e:
                LOGS.warning(f"[local_db] Failed removing deleted thumb {thumb}: {e}")


def save2db_lcl(db=None, data=None, meta_data=None) -> bool:
    cur, closed = _get_state_status()
    if cur is not None:
        if db == "batches":
            return _commit(batches=data if data is not None else _bot.batch_queue)
        if db == "queue_meta":
            return _commit(queue_meta=data if data is not None else _bot.queue_meta)
        stores = dict(
            queue=data if data is not None else _bot.queue,
            queue_meta=meta_data if meta_data is not None else _bot.queue_meta,
        )
        if db is None:
            stores["batches"] = _bot.batch_queue
        return _commit(**stores)
    if closed:
        LOGS.error("[local_db] Refusing legacy .pkl write after SQLite DB was closed (%s).", db or "queue")
        return False
    writes = []
    if db is None:
        writes.append(_atomic_pickle_dump(dict(_bot.queue), local_qdb))
        writes.append(_atomic_pickle_dump(dict(_bot.batch_queue), local_qdb2))
        meta_to_dump = meta_data if meta_data is not None else dict(_bot.queue_meta)
        if meta_to_dump or file_exists(local_qmdb):
            writes.append(_atomic_pickle_dump(meta_to_dump, local_qmdb))
    elif db == "batches":
        writes.append(
            _atomic_pickle_dump(
                data if data is not None else dict(_bot.batch_queue), local_qdb2
            )
        )
    elif db == "queue_meta":
        writes.append(
            _atomic_pickle_dump(
                data if data is not None else dict(_bot.queue_meta), local_qmdb
            )
        )
    else:
        writes.append(
            _atomic_pickle_dump(
                data if data is not None else dict(_bot.queue), local_qdb
            )
        )
        meta_to_dump = meta_data if meta_data is not None else dict(_bot.queue_meta)
        if meta_to_dump or file_exists(local_qmdb):
            writes.append(_atomic_pickle_dump(meta_to_dump, local_qmdb))
    if not all(writes):
        LOGS.error(
            "[local_db] Persistence write incomplete for %s", db or "queue and batches"
        )
        return False
    return True


def save_queue_and_batches_lcl(
    queue_snap=None, meta_snap=None, batches_snap=None
) -> bool:
    """Persist queue (+ queue_meta) and batches atomically in one SQLite transaction when available."""
    q_data = queue_snap if queue_snap is not None else _bot.queue
    qm_data = meta_snap if meta_snap is not None else _bot.queue_meta
    b_data = batches_snap if batches_snap is not None else _bot.batch_queue
    cur, closed = _get_state_status()
    if cur is not None:
        return _commit(queue=q_data, queue_meta=qm_data, batches=b_data)
    if closed:
        LOGS.error("[local_db] Refusing legacy .pkl write after SQLite DB was closed (queue+batches).")
        return False
    writes = [
        _atomic_pickle_dump(dict(q_data), local_qdb),
        _atomic_pickle_dump(dict(b_data), local_qdb2),
    ]
    if qm_data or file_exists(local_qmdb):
        writes.append(_atomic_pickle_dump(dict(qm_data), local_qmdb))
    if not all(writes):
        LOGS.error("[local_db] Persistence write incomplete for queue and batches")
        return False
    return True


def save2db_lcl2(db, data=None) -> bool:
    cur, closed = _get_state_status()
    if cur is not None:
        if db is None:
            return _commit(
                users=list_to_str(data if data is not None else _bot.temp_users)
            )
        if db == "rss":
            return _commit(rss=data if data is not None else _bot.rss_dict)
        if db == "history":
            return _commit(history=data if data is not None else _bot.encode_history)
        if db == "cus_rename":
            return _commit(
                cus_rename=data
                if data is not None
                else _bot.custom_rename or DELETED_OVERRIDE_SENTINEL
            )
        if db == "thumb":
            return _commit(
                thumb=DELETED_OVERRIDE_SENTINEL
                if data is None or is_deleted_override_sentinel(data)
                else False
            )
        if db in ("ffmpeg", "ffmpeg2", "ffmpeg3", "ffmpeg4"):
            with _local_db_lock:
                state = _state
                if state is None:
                    return False
                try:
                    with state.lock:
                        state.write(
                            overrides=state.read("overrides", {})
                            | {db: data if data is not None else DELETED_OVERRIDE_SENTINEL}
                        )
                    return True
                except Exception:
                    LOGS.exception("Cannot commit override %s.", db)
                    return False
        if db in OVERRIDE_STORES and (data is None or is_deleted_override_sentinel(data)):
            return _commit(**{db: dict(DELETED_OVERRIDE_SENTINEL)}) if db in ("cus_rename", "thumb") else True
        return True
    if closed:
        LOGS.error("[local_db] Refusing legacy .pkl write after SQLite DB was closed (%s).", db or "t_users")
        return False
    ok = True
    if db is None:
        users = data if data is not None else list(_bot.temp_users)
        ok = _atomic_pickle_dump(list_to_str(users), local_udb)
    elif db == "rss":
        ok = _atomic_pickle_dump(
            data if data is not None else dict(_bot.rss_dict), local_rdb
        )
    elif db == "cus_rename":
        if (
            is_deleted_override_sentinel(data)
            or data is None
            and _bot.custom_rename is None
        ):
            val = dict(DELETED_OVERRIDE_SENTINEL)
        else:
            val = data if data is not None else _bot.custom_rename
        ok = _atomic_pickle_dump(val, local_cdb)
    elif db == "history":
        ok = _atomic_pickle_dump(
            data if data is not None else dict(_bot.encode_history), local_hdb
        )
    elif db == "thumb":
        if is_deleted_override_sentinel(data) or data is None:
            ok = _atomic_pickle_dump(dict(DELETED_OVERRIDE_SENTINEL), local_tdb)
        else:
            ok = clear_local_thumb_deleted()
    if not ok:
        LOGS.error(
            "[local_db] Persistence write incomplete for %s", db or "temporary users"
        )
    return ok
