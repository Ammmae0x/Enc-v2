import asyncio
import time
import tempfile

import aiofiles

from pymongo import MongoClient, ReadPreference, timeout
from pymongo.errors import ConnectionFailure, ExecutionTimeout, PyMongoError

from bot import *
from bot.config import _bot, conf
from bot.utils.bot_utils import atomic_write_text, safe_read_text
from bot.utils.deployment_revision import runtime_revision
from bot.utils.local_db_utils import (
    DELETED_OVERRIDE_SENTINEL,
    OVERRIDE_STORES,
    is_deleted_override_sentinel,
    is_local_thumb_deleted,
    load_local_db,
    restore_thumb_from_payload,
    save2db_lcl2,
)
from bot.utils.mongo_blob import decode_mongo_field
from bot.utils.os_utils import file_exists
from bot.utils.persistence_compat import (
    normalize_batch_queue_dict,
    normalize_queue_dict,
    normalize_queue_meta_dict,
    patch_str_compat,
    safe_pickle_loads,
)

patch_str_compat()
_UNSET = object()

LOGS.info("=" * 30)
LOGS.info(f"Python version: {sys.version.split()[0]}")

vmsg = f"Warning: {version_file} is missing!"
if file_exists(version_file):
    ver = safe_read_text(version_file, "Unknown", strip=True) or "Unknown"
    vmsg = f"Bot version: {ver}"

revision = runtime_revision(_bot.repo_branch)
LOGS.info(f"Branch: {revision.branch or 'Unknown!'}")
LOGS.info(vmsg)
LOGS.info(f"Revision: {revision.label or 'Unknown!'}")

def _detect_container_or_railway() -> bool:
    """Detect Docker/Railway container runtime across legacy and PaaS environments."""
    return bool(
        os.path.exists("/.dockerenv")
        or os.environ.get("RAILWAY_ENVIRONMENT")
        or os.environ.get("RAILWAY_PROJECT_ID")
        or os.path.isdir("/bot")
        or os.path.isdir("/tgenc")
    )


if _detect_container_or_railway():
    _bot.docker_deployed = True
    LOGS.info("Docker: Yes")

LOGS.info("=" * 30)

def download_env_thumb_if_needed(
    thumb_url: str | None = None,
    thumb_path: str | None = None,
    sentinel_path: str | None = None,
) -> bool:
    """Download `conf.THUMB` on startup unless deleted via sentinel or replaced locally."""
    url = (conf.THUMB if thumb_url is None else thumb_url) or ""
    target = thumb if thumb_path is None else thumb_path
    if not url or not target:
        return False
    if is_local_thumb_deleted(sentinel_path):
        if file_exists(target):
            try:
                os.remove(target)
            except OSError as exc:
                LOGS.warning(f"[before] Failed removing deleted thumbnail {target}: {exc}")
        LOGS.info("[before] Skipping conf.THUMB download due to deletion sentinel.")
        return False
    if file_exists(target) and os.path.getsize(target) > 0:
        return False
    parent = os.path.dirname(os.path.abspath(target)) or "."
    os.makedirs(parent, exist_ok=True)
    from bot.utils.public_http import request

    async def download():
        limit = 32 * 1024 * 1024
        size = 0
        async with asyncio.timeout(20), request("GET", url, timeout=20) as response:
            response.raise_for_status()
            if response.status != 200 or (response.content_length or 0) > limit:
                return False
            async with aiofiles.open(tmp_target, "wb") as handle:
                async for chunk in response.content.iter_chunked(65536):
                    size += len(chunk)
                    if size > limit:
                        return False
                    await handle.write(chunk)
        return bool(size)

    tmp_target = None
    try:
        with tempfile.NamedTemporaryFile(dir=parent, suffix=".tmp", delete=False) as handle:
            tmp_target = handle.name
        if not asyncio.run(download()):
            return False
        os.replace(tmp_target, target)
        return True
    except Exception as exc:
        LOGS.warning("[before] Failed downloading conf.THUMB (%s)", type(exc).__name__)
        return False
    finally:
        if tmp_target:
            try:
                os.remove(tmp_target)
            except OSError:
                pass

if conf.CUSTOM_RENAME:
    _bot.custom_rename = conf.CUSTOM_RENAME

if conf.NO_TEMP_PM:
    _bot.temp_only_in_group = True

if conf.REPORT_FAILED:
    _bot.report_failed_dl = True
    _bot.report_failed_enc = True

if conf.REPORT_FAILED_DL:
    _bot.report_failed_dl = True

if conf.REPORT_FAILED_ENC:
    _bot.report_failed_enc = True


ff_files = {
    ffmpeg_file2: conf.FFMPEG2,
    ffmpeg_file3: conf.FFMPEG3,
    ffmpeg_file4: conf.FFMPEG4,
    mux_file: conf.MUX_ARGS,
}

if not file_exists(ffmpeg_file) or os.path.getsize(ffmpeg_file) == 0:
    atomic_write_text(ffmpeg_file, str(conf.FFMPEG) + "\n")

for f_path, value in ff_files.items():
    if (not file_exists(f_path) or os.path.getsize(f_path) == 0) and value:
        atomic_write_text(f_path, str(value) + "\n")

if not conf.USE_ANILIST:
    Path("NO_PARSE").touch()

if not conf.USE_CAPTION:
    Path("NO_CAPTION").touch()

dirs = (
    "downloads/",
    "dump/",
    "encode/",
    "minfo/",
    "mux/",
    "temp/",
)
for dir_ in dirs:
    if not os.path.isdir(dir_):
        os.mkdir(dir_)


if conf.TEMP_USER:
    for t in conf.TEMP_USER.split():
        if t in conf.OWNER.split():
            continue
        if t not in _bot.temp_users:
            _bot.temp_users.append(t)


def load_db(_db, _key, var, var_type=None):
    if _db is None:
        return
    from bot.utils import local_db_utils

    try:
        query = _db.find_one({"_id": bot_id}, {_key: 1})
    except Exception as e:
        LOGS.error(f"[load_db] MongoDB query error for key {_key}: {e}")
        local_db_utils.mark_store_unhydrated(_key)
        return

    raw = query.get(_key) if isinstance(query, dict) else None
    if not raw:
        local_db_utils.mark_store_hydrated(_key)
        return

    try:
        if _key in ("queue", "queue_meta", "batches"):
            out = decode_mongo_field(_db, _key, raw, default=_UNSET, owner_id=bot_id)
        else:
            out = safe_pickle_loads(raw, default=_UNSET)
    except (PyMongoError, ValueError) as e:
        LOGS.error(f"[load_db] MongoDB decode error for key {_key}: {e}")
        local_db_utils.mark_store_unhydrated(_key)
        return
    if out is _UNSET:
        LOGS.warning(f"[load_db] No valid data restored for key {_key}")
        local_db_utils.mark_store_unhydrated(_key)
        return

    if is_deleted_override_sentinel(out) or (out is None and _key in OVERRIDE_STORES):
        if var_type == "cust_r" or _key == "cus_rename":
            _bot.custom_rename = None
        else:
            if _key == "thumb" or var_type == "thumb":
                try:
                    save2db_lcl2("thumb", dict(DELETED_OVERRIDE_SENTINEL))
                except Exception as exc:
                    LOGS.warning(f"[load_db] Failed syncing local thumb deletion sentinel: {exc}")
            if isinstance(var, str) and var and file_exists(var):
                try:
                    os.remove(var)
                except OSError as exc:
                    LOGS.warning(f"[load_db] Failed removing deleted override file {var}: {exc}")
        local_db_utils.mark_store_hydrated(_key)
        LOGS.info(f"[load_db] Applied deletion sentinel for {_key}.")
        return

    if out is None:
        LOGS.warning(f"[load_db] No valid data restored for key {_key}")
        local_db_utils.mark_store_unhydrated(_key)
        return

    if var_type == "list":
        if isinstance(out, str):
            for item in out.split():
                if item in conf.OWNER.split():
                    continue
                if item not in var:
                    var.append(item)
        elif isinstance(out, (list, tuple, set)):
            for item in out:
                item_str = str(item)
                if item_str in conf.OWNER.split():
                    continue
                if item_str not in var:
                    var.append(item_str)
        local_db_utils.mark_store_hydrated(_key)
    elif var_type == "dict":
        if _key == "queue":
            out = normalize_queue_dict(out)
        elif _key == "queue_meta":
            out = normalize_queue_meta_dict(out)
        elif _key == "batches":
            out = normalize_batch_queue_dict(out)
        if isinstance(out, dict):
            var.update(out)
            local_db_utils.mark_store_hydrated(_key)
            LOGS.info(f"[load_db] Restored {_key} with {len(out)} items.")
        else:
            local_db_utils.mark_store_unhydrated(_key)
    elif var_type == "cust_r":
        if isinstance(out, str):
            _bot.custom_rename = out.strip()
        else:
            _bot.custom_rename = str(out).strip()
        local_db_utils.mark_store_hydrated(_key)
    elif var_type == "thumb":
        target = str(var or thumb)
        if restore_thumb_from_payload(out, target):
            local_db_utils.mark_store_hydrated(_key)
            LOGS.info(f"[load_db] Restored custom thumbnail to {target}.")
        else:
            local_db_utils.mark_store_unhydrated(_key)
    elif var_type == "state_store":
        try:
            state, closed = local_db_utils._get_state_status()
            if state is None and not closed:
                state = local_db_utils.init_local_db()
            if state is None:
                local_db_utils.mark_store_unhydrated(_key)
                return
            state.write(**{_key: out})
            local_db_utils.mark_store_hydrated(_key)
            LOGS.info(f"[load_db] Restored state store {_key} from MongoDB.")
        except Exception as e:
            local_db_utils.mark_store_unhydrated(_key)
            LOGS.error(f"[load_db] Failed restoring state store {_key} to SQLite: {e}")
    else:
        try:
            if isinstance(out, str):
                atomic_write_text(var, out + "\n")
            elif out is not None:
                atomic_write_text(var, str(out) + "\n")
            local_db_utils.mark_store_hydrated(_key)
        except Exception as e:
            local_db_utils.mark_store_unhydrated(_key)
            LOGS.error(f"[load_db] Failed to write file {var} for key {_key}: {e}")


def hydrate_mongo_queue(collection) -> bool:
    """Publish queue state only after validating the full MongoDB snapshot."""
    from bot.utils import local_db_utils

    stores = {
        "queue": (_bot.queue, normalize_queue_dict),
        "queue_meta": (_bot.queue_meta, normalize_queue_meta_dict),
        "batches": (_bot.batch_queue, normalize_batch_queue_dict),
    }
    for name in stores:
        local_db_utils.mark_store_unhydrated(name)
    for delay in (0, 0.25, 0.5):
        if delay:
            time.sleep(delay)
        try:
            with timeout(10):
                doc = collection.find_one({"_id": bot_id}, dict.fromkeys(stores, 1)) or {}
            # Legacy roots may omit never-written fields. An explicit null is malformed.
            decoded = {
                name: decode_mongo_field(
                    collection, name, doc[name], default=_UNSET, owner_id=bot_id, network_timeout=25,
                ) if name in doc else {}
                for name in stores
            }
            break
        except (ConnectionFailure, ExecutionTimeout):
            continue
        except (PyMongoError, ValueError) as e:
            LOGS.error(f"[startup] MongoDB queue hydration failed: {e}")
            return False
    else:
        LOGS.error("[startup] MongoDB queue hydration exhausted its read retries.")
        return False

    hydrated = {}
    for name, (_, normalize) in stores.items():
        if not isinstance(decoded[name], dict):
            LOGS.error("[startup] Invalid MongoDB payload for %s. Queue hydration blocked.", name)
            return False
        hydrated[name] = normalize(decoded[name])

    from bot.utils.web_subs import retry_metadata

    hydrated["queue_meta"] = {
        key: retry_metadata(meta) if isinstance(meta, dict) and meta.get("web_subtitle") else meta
        for key, meta in hydrated["queue_meta"].items()
    }
    for name, (target, _) in stores.items():
        target.clear()
        target.update(hydrated[name])
    for name in stores:
        local_db_utils.mark_store_hydrated(name)
    return True


def load_mongo_media_os_stores(_filterdb) -> None:
    """Ensure local state is initialized and hydrate all Media OS / web stores from MongoDB."""
    from bot.utils import local_db_utils
    from bot.utils.sqlite_state import BUILTIN_STORES

    state, closed = local_db_utils._get_state_status()
    if state is None and not closed:
        local_db_utils.init_local_db()
    if _filterdb is None:
        return
    for store_name in BUILTIN_STORES:
        load_db(_filterdb, store_name, None, "state_store")


if conf.DATABASE_URL:
    cluster = MongoClient(
        conf.DATABASE_URL,
        maxPoolSize=5,
        maxIdleTimeMS=60000,
        serverSelectionTimeoutMS=10000,
        connectTimeoutMS=10000,
    )
    db = cluster[conf.DBNAME]
    queuedb = db.get_collection("queue", read_preference=ReadPreference.PRIMARY)
    ffmpegdb = db["code"]
    filterdb = db["filter"]
    rssdb = db["rss"]
    userdb = db["users"]

    hydrate_mongo_queue(queuedb)
    load_db(userdb, "t_users", _bot.temp_users, "list")
    load_db(filterdb, "autoname", rename_file)
    load_db(filterdb, "cus_rename", None, "cust_r")
    load_db(ffmpegdb, "ffmpeg", ffmpeg_file)
    load_db(filterdb, "filter", filter_file)
    load_db(ffmpegdb, "mux_args", mux_file)
    load_db(rssdb, "rss", _bot.rss_dict, "dict")
    load_db(filterdb, "history", _bot.encode_history, "dict")
    load_db(filterdb, "presets", ".presets.json")
    load_db(filterdb, "window", ".window.txt")
    load_db(filterdb, "settings", ".settings.json")
    load_db(filterdb, "watermark", ".watermark.json")
    load_db(filterdb, "failed_jobs", ".failed_jobs.json")
    load_db(filterdb, "quarantine", ".quarantine.json")
    load_db(filterdb, "autorules", ".autorules.json")
    load_db(filterdb, "thumb", thumb, "thumb")
    load_mongo_media_os_stores(filterdb)
    other_ff = [
        ("ffmpeg2", ffmpeg_file2),
        ("ffmpeg3", ffmpeg_file3),
        ("ffmpeg4", ffmpeg_file4),
    ]
    for ff in other_ff:
        load_db(ffmpegdb, ff[0], ff[1])


else:
    queuedb = ffmpegdb = filterdb = rssdb = userdb = None

    load_local_db()

try:
    from bot.utils.watermark_utils import restore_watermark_image_if_needed

    restore_watermark_image_if_needed()
except Exception as _wm_rest_exc:
    LOGS.debug(f"[watermark] Boot image restore skipped: {_wm_rest_exc}")


try:
    from bot.workers.auto.transcode import load_failed_jobs_from_disk

    _restored_fj = load_failed_jobs_from_disk()
    if _restored_fj:
        LOGS.info(f"[failed_jobs] Restored {_restored_fj} persistent failed job(s) on boot.")
except Exception as _fj_exc:
    LOGS.debug(f"[failed_jobs] Boot restore skipped: {_fj_exc}")

try:
    from bot.utils import local_db_utils as _j_lcl
    from bot.utils.journal_utils import prune_orphaned_checkpoints
    from bot.utils.queue_utils import get_protected_qids

    if conf.DATABASE_URL and _j_lcl.is_store_unhydrated("queue"):
        LOGS.warning(
            "[journal] Skipping orphaned checkpoint prune on boot: MongoDB 'queue' failed hydration."
        )
    else:
        _pruned_j = prune_orphaned_checkpoints(_bot.queue.keys() | get_protected_qids())
        if _pruned_j:
            LOGS.info(f"[journal] Pruned {_pruned_j} orphaned crash-recovery checkpoint(s) on boot.")
except Exception as _j_exc:
    LOGS.debug(f"[journal] Startup prune skipped: {_j_exc}")

try:
    from bot.utils.bot_utils import hbs as _pf_hbs
    from bot.workers.downloaders.dl_helpers import prefetch_manager

    _pf_cnt, _pf_bytes = prefetch_manager.cleanup_orphaned_staging_files("downloads")
    if _pf_cnt:
        LOGS.info(
            f"[PrefetchManager] Cleaned {_pf_cnt} orphaned staging file(s) "
            f"({_pf_hbs(_pf_bytes) or '0 B'}) on boot."
        )
except Exception as _pf_exc:
    LOGS.debug(f"[PrefetchManager] Boot staging cleanup skipped: {_pf_exc}")

from bot.utils.encode_staging import sweep_staging

sweep_staging()

No_Flood = {}



class EnTimer:
    def __init__(self):
        self.ind_pause = conf.LOCK_ON_STARTUP
        self.time = 0
        self.msg = []

    async def start(self):
        from bot.utils.bot_utils import track_background_task

        self._task = track_background_task(self.timer(), name="entimer")

    async def timer(self):
        last_logged_pause = 0
        while True:
            while self.ind_pause or self.time > 0:
                if 0 not in _bot.paused:
                    _bot.paused.insert(0, 0)
                await asyncio.sleep(1)
                now = time.time()
                if now - last_logged_pause >= 300:
                    last_logged_pause = now
                    str_ = "Paused "
                    if self.ind_pause:
                        str_ += "Indefinitely!"
                    else:
                        str_ += f"for {self.time}s"
                    LOGS.info(f"[EnTimer] {str_}")
                if self.time:
                    self.ind_pause = False
                    self.time = self.time - 1
            await asyncio.sleep(1)
            if 0 in _bot.paused:
                _bot.paused[:] = [x for x in _bot.paused if x != 0]
            if self.msg and not (self.time or self.ind_pause):
                try:
                    from bot.utils.msg_utils import edit_message
                    for msg in self.msg:
                        await edit_message(
                            msg,
                            "<b>Timer ended or cancelled and bot has been unpaused.</b>",
                            force=True,
                            min_interval=0.0,
                            parse_mode="html",
                        )
                except Exception:
                    pass
                self.msg = []

    def new_timer(self, new_time, lmsg=None):
        if isinstance(new_time, int):
            self.time = new_time
            self.msg = lmsg

    def pause_indefinitely(self, lmsg=None):
        self.ind_pause = True
        self.time = 0
        self.msg = lmsg

    def stop_timer(self):
        self.time = 0
        self.ind_pause = False


entime = EnTimer()
