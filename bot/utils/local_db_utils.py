import os
import pickle

from bot import LOGS, _bot, local_cdb, local_qdb, local_qdb2, local_rdb, local_udb

from .bot_utils import list_to_str
from .os_utils import file_exists
from .persistence_compat import (
    normalize_batch_queue_dict,
    normalize_queue_dict,
    safe_pickle_load,
)


def _atomic_pickle_dump(obj, filepath):
    tmp_path = f"{filepath}.tmp"
    try:
        with open(tmp_path, "wb") as file:
            pickle.dump(obj, file)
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


def save2db_lcl():
    _atomic_pickle_dump(_bot.queue, local_qdb)
    _atomic_pickle_dump(_bot.batch_queue, local_qdb2)


def save2db_lcl2(db):
    if db is None:
        _atomic_pickle_dump(list_to_str(_bot.temp_users), local_udb)
    elif db == "rss":
        _atomic_pickle_dump(_bot.rss_dict, local_rdb)
    elif db == "cus_rename":
        _atomic_pickle_dump(_bot.custom_rename, local_cdb)
