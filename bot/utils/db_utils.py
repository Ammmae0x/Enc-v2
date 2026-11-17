import copy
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


async def save2db(db="queue", retries=3):
    if db == "batches":
        async with batch_lock:
            snap = copy.deepcopy(_bot.batch_queue)
    else:
        async with queue_lock:
            snap = copy.deepcopy(_bot.queue)
    if not database:
        return await sync_to_async(save2db_lcl, db, snap)
    data = pickle.dumps(snap)
    _update = {db: data}
    while retries:
        try:
            await sync_to_async(
                queuedb.update_one, _filter, {"$set": _update}, upsert=True
            )
            break
        except ServerSelectionTimeoutError as e:
            retries -= 1
            if not retries:
                raise e
            await asyncio.sleep(0.5)


async def save2db2(data: dict | str = False, db: str = None):
    if data is False:
        snap = list(_bot.temp_users)
        if not database:
            await sync_to_async(save2db_lcl2, db, snap)
            return
        tusers = list_to_str(snap)
        serialized = pickle.dumps(tusers)
        _update = {"t_users": serialized}
        await sync_to_async(userdb.update_one, _filter, {"$set": _update}, upsert=True)
        return

    if db == "rss":
        async with rss_dict_lock:
            snap = copy.deepcopy(data if isinstance(data, dict) else _bot.rss_dict)
    elif isinstance(data, dict):
        snap = copy.deepcopy(data)
    else:
        snap = data

    if not database:
        if db in ("rss", "cus_rename", "history"):
            await sync_to_async(save2db_lcl2, db, snap)
        return

    p_data = pickle.dumps(snap)
    _update = {db: p_data}
    if db in ("ffmpeg", "mux_args", "ffmpeg2", "ffmpeg3", "ffmpeg4"):
        await sync_to_async(
            ffmpegdb.update_one, _filter, {"$set": _update}, upsert=True
        )
        return
    if db in ("autoname", "cus_rename", "filter", "history"):
        await sync_to_async(
            filterdb.update_one, _filter, {"$set": _update}, upsert=True
        )
        return
    if db == "rss":
        await sync_to_async(rssdb.update_one, _filter, {"$set": _update}, upsert=True)
        return
