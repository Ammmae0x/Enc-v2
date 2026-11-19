import os
import pickle
import threading
import uuid

from bot import LOGS, _bot, local_cdb, local_hdb, local_qdb, local_qdb2, local_qmdb, local_rdb, local_udb

from .bot_utils import list_to_str
from .os_utils import file_exists
from .persistence_compat import (
    normalize_batch_queue_dict,
    normalize_queue_dict,
    safe_pickle_load,
)

_local_db_lock = threading.Lock()
_local_db_file_locks: dict[str, threading.Lock] = {}


def _get_file_lock(filepath: str) -> threading.Lock:
    norm = os.path.abspath(filepath)
    with _local_db_lock:
        lock = _local_db_file_locks.get(norm)
        if lock is None:
            lock = threading.Lock()
            _local_db_file_locks[norm] = lock
        return lock


def _atomic_pickle_dump(obj, filepath):
    payload = pickle.dumps(obj)
    tmp_path = f"{filepath}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
    with _get_file_lock(filepath):
        try:
            with open(tmp_path, "wb") as file:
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


def load_local_db():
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
                _bot.queue_meta.update(local_qmeta)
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
                local_format = safe_pickle_load(file)
            if local_format is not None:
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


def save2db_lcl(db=None, data=None, meta_data=None):
    if db is None:
        _atomic_pickle_dump(dict(_bot.queue), local_qdb)
        _atomic_pickle_dump(dict(_bot.batch_queue), local_qdb2)
        meta_to_dump = meta_data if meta_data is not None else dict(_bot.queue_meta)
        if meta_to_dump or file_exists(local_qmdb):
            _atomic_pickle_dump(meta_to_dump, local_qmdb)
    elif db == "batches":
        _atomic_pickle_dump(data if data is not None else dict(_bot.batch_queue), local_qdb2)
    elif db == "queue_meta":
        _atomic_pickle_dump(data if data is not None else dict(_bot.queue_meta), local_qmdb)
    else:
        _atomic_pickle_dump(data if data is not None else dict(_bot.queue), local_qdb)
        meta_to_dump = meta_data if meta_data is not None else dict(_bot.queue_meta)
        if meta_to_dump or file_exists(local_qmdb):
            _atomic_pickle_dump(meta_to_dump, local_qmdb)


def save2db_lcl2(db, data=None):
    if db is None:
        users = data if data is not None else list(_bot.temp_users)
        _atomic_pickle_dump(list_to_str(users), local_udb)
    elif db == "rss":
        _atomic_pickle_dump(data if data is not None else dict(_bot.rss_dict), local_rdb)
    elif db == "cus_rename":
        val = data if data is not None else _bot.custom_rename
        _atomic_pickle_dump(val, local_cdb)
    elif db == "history":
        _atomic_pickle_dump(data if data is not None else dict(_bot.encode_history), local_hdb)
