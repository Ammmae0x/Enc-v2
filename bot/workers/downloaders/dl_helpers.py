import json
import uuid

from pyrogram import errors as pyro_errors

from bot import asyncio, math, os, pyro, qb_lock, qbClient, queue_lock, time
from bot.config import _bot, conf
from bot.utils.bot_utils import (
    Qbit_c,
    encode_info as einfo,
    get_aria2,
    get_queue,
    hbs,
    replace_proxy,
    sync_to_async,
    time_formatter,
    track_background_task,
)
from bot.utils.log_utils import log, logger
from bot.utils.os_utils import s_remove, safe_join_under
from bot.utils.tg_gate import normalize_parse_mode, tg_gate
from bot.utils.time_utils import format_eta_value
from bot.utils.ui_utils import render_transfer_card

_cache_task: asyncio.Task | None = None
_cache_dl_path: str | None = None
_cache_stage_path: str | None = None
_cache_target_qid = None
_self_cached_qid = None
_cache_run_token: str | None = None
_last_progress_edit: float = 0.0
_progress_editing: bool = False
_last_message_edits: dict = {}
_MAX_LAST_EDIT_ENTRIES: int = 500
_editing_messages: set = set()


def clean_aria_dl(download):
    aria2 = get_aria2()
    download.remove(force=True, files=True)
    if download.following_id:
        download = aria2.get_download(download.following_id)
        download.remove(force=True, files=True)


def rm_leech_file(*gids):
    for gid in gids:
        try:
            if not gid:
                continue
            aria2 = get_aria2()
            download = aria2.get_download(gid)
            download.remove(force=True, files=True)
            if download.followed_by_ids:
                download = aria2.get_download(download.followed_by_ids[0])
                download.remove(force=True, files=True)
        except Exception as _exc:
            log(_exc)


def get_qbclient(temp=False):
    if qbClient is None:
        raise RuntimeError("qbittorrent-api is not installed in this environment.")
    port = conf.QBIT_PORT if not temp else conf.QBIT_PORT2
    return qbClient(
        host="localhost",
        port=port,
        VERIFY_WEBUI_CERTIFICATE=False,
        REQUESTS_ARGS={"timeout": (30, 60)},
    )


async def rm_torrent_file(*hashes, qb=None):
    if not qb:
        qb = await sync_to_async(get_qbclient)
    for hash in hashes:
        try:
            await sync_to_async(
                qb.torrents_delete, delete_files=True, torrent_hashes=hash
            )
        except Exception as _exc:
            log(_exc)


async def rm_torrent_tag(*tags, qb=None):
    if not qb:
        qb = await sync_to_async(get_qbclient)
    for tag in tags:
        try:
            await sync_to_async(qb.torrents_delete_tags, tags=tag)
        except Exception as _exc:
            log(_exc)


async def get_files_from_torrent(hash, tag=None, qb=None):
    # qb.login()
    qb = await sync_to_async(get_qbclient) if not qb else qb
    torrent = await sync_to_async(qb.torrents_info, torrent_hashes=hash, tag=tag)
    if not torrent:
        return []
    files = torrent[0].files
    file_list = [file["name"] for file in files]
    return file_list


def _prefetch_stage_path(dl: str, target_qid, run_token: str) -> str:
    """Build an isolated staging path under `<dl_dir>/.prefetch/` that never collides with foreground `.temp`."""
    import hashlib

    base_dir = os.path.dirname(os.path.abspath(dl)) or os.path.abspath("downloads")
    pref_dir = os.path.join(base_dir, ".prefetch")
    qid_hex = hashlib.sha1(str(target_qid or dl).encode("utf-8", errors="ignore")).hexdigest()[:12]
    return os.path.join(pref_dir, f"{qid_hex}.{run_token[:8]}.part")


def cancel_prefetch(target_qid=None, *, force: bool = False) -> bool:
    """Cancel an in-flight background prefetch task and remove orphaned cached artifacts.

    When `target_qid` is provided (and `force` is False), cancellation/cleanup only
    applies if the active prefetch belongs to that queue item, leaving multi-pass
    self-cache (`_self_cached_qid`) untouched unless `force=True` or `target_qid == _self_cached_qid`.
    Never synchronously unlinks an active in-flight staging/.temp file while `_cache_task` is running
    (so `wzgram`'s `handle_download` never hits `FileNotFoundError` and foreground `.temp` is never touched).
    """
    global _cache_task, _cache_dl_path, _cache_stage_path, _cache_target_qid, _cache_run_token, _self_cached_qid
    if force or (target_qid is not None and _self_cached_qid == target_qid):
        _self_cached_qid = None
    matches = force or target_qid is None or _cache_target_qid == target_qid
    if not matches:
        return False

    acted = False
    _cache_run_token = None
    task_running = _cache_task is not None and not _cache_task.done()
    if task_running:
        _cache_task.cancel()
        acted = True
    dl_path = _cache_dl_path
    stage_path = _cache_stage_path
    # Only unlink synchronously when the background task is already finished/absent;
    # an in-flight task cleans up its own isolated staging path inside media_download_slot.
    if not task_running:
        if stage_path:
            s_remove(stage_path, f"{stage_path}.temp")
            acted = True
        if dl_path and (force or target_qid is not None or _cache_target_qid is not None):
            s_remove(dl_path, f"{dl_path}.temp")
            acted = True
    _cache_task = None
    _cache_target_qid = None
    _cache_dl_path = None
    _cache_stage_path = None
    if _self_cached_qid is None:
        _bot.cached = False
    return acted


def clear_self_cache(target_qid=None) -> None:
    """Clear current job's multi-pass self-cache flag without clobbering another job's prefetch."""
    global _self_cached_qid
    if target_qid is None or _self_cached_qid == target_qid:
        _self_cached_qid = None
        if _cache_target_qid is None and not (_cache_task is not None and not _cache_task.done()):
            _bot.cached = False


async def download2(dl, file, message=None, e=None, target_qid=None):
    global _cache_task, _cache_dl_path, _cache_stage_path, _cache_target_qid, _cache_run_token
    run_token = uuid.uuid4().hex
    stage_path = _prefetch_stage_path(dl, target_qid, run_token)
    try:
        os.makedirs(os.path.dirname(stage_path), exist_ok=True)
    except OSError:
        stage_path = dl
    try:
        async def _run_download(my_token: str, my_stage: str):
            max_attempts = 2
            curr_attempt = 1
            try:
                res = None
                dl_t0 = time.monotonic()
                dl_snap = tg_gate.media_gate.snapshot_aimd_counters()
                while curr_attempt <= max_attempts:
                    try:
                        async with tg_gate.media_download_slot(
                            is_prefetch=True,
                            cancel_prefetch_cb=lambda qid=target_qid: cancel_prefetch(target_qid=qid),
                        ):
                            try:
                                dl_t0 = time.monotonic()
                                dl_snap = tg_gate.media_gate.snapshot_aimd_counters()
                                if not message:
                                    res = await pyro.download_media(
                                        message=file,
                                        file_name=my_stage,
                                    )
                                else:
                                    ttt = time.time()
                                    media_type = str(message.media)
                                    if media_type == "MessageMediaType.DOCUMENT":
                                        media_mssg = "Downloading a file…"
                                    else:
                                        media_mssg = "Downloading a video…"
                                    res = await pyro.download_media(
                                        message=message,
                                        file_name=my_stage,
                                        progress=progress_for_pyrogram,
                                        progress_args=(pyro, media_mssg, e, ttt),
                                    )
                            except asyncio.CancelledError:
                                # Clean our isolated staging file BEFORE releasing _dl_semaphore
                                s_remove(my_stage, f"{my_stage}.temp")
                                if not tg_gate.media_gate.has_foreground_download():
                                    s_remove(f"{dl}.temp")
                                if _cache_run_token == my_token:
                                    _bot.cached = False
                                raise
                        break
                    except pyro_errors.FloodWait as fw_err:
                        wait_sec = float(getattr(fw_err, "value", 1) or 1)
                        await tg_gate.record_flood_wait(wait_sec, method="download_media")
                        if wait_sec > 30.0 or curr_attempt >= max_attempts:
                            raise
                        await asyncio.sleep(wait_sec + 1.0)
                        curr_attempt += 1
                        continue
                dl_elapsed = time.monotonic() - dl_t0
                actual_path = res or my_stage
                if (
                    _cache_run_token == my_token
                    and actual_path
                    and os.path.isfile(actual_path)
                    and os.path.getsize(actual_path) > 0
                ):
                    final_path = dl
                    if os.path.abspath(actual_path) != os.path.abspath(dl):
                        os.makedirs(os.path.dirname(os.path.abspath(dl)) or ".", exist_ok=True)
                        os.replace(actual_path, dl)
                    else:
                        final_path = actual_path
                    tg_gate.media_gate.log_download_complete(
                        os.path.basename(final_path),
                        os.path.getsize(final_path),
                        dl_elapsed,
                        dl_snap,
                    )
                    if _cache_run_token == my_token:
                        _bot.cached = True
                    return final_path
                if _cache_run_token == my_token:
                    _bot.cached = False
                s_remove(my_stage, f"{my_stage}.temp")
                if not tg_gate.media_gate.has_foreground_download():
                    s_remove(f"{dl}.temp")
                return None
            except asyncio.CancelledError:
                if _cache_run_token == my_token:
                    _bot.cached = False
                s_remove(my_stage, f"{my_stage}.temp")
                if not tg_gate.media_gate.has_foreground_download():
                    s_remove(f"{dl}.temp")
                raise
            except Exception as exc:
                if _cache_run_token == my_token:
                    _bot.cached = False
                s_remove(my_stage, f"{my_stage}.temp")
                if not tg_gate.media_gate.has_foreground_download():
                    s_remove(f"{dl}.temp")
                await logger(exc)
                return None

        _cache_target_qid = target_qid
        _cache_dl_path = dl
        _cache_stage_path = stage_path
        _cache_run_token = run_token
        _cache_task = track_background_task(
            _run_download(run_token, stage_path),
            name=f"prefetch:{target_qid}",
        )
        return _cache_task
    except Exception as exc:
        if _cache_run_token == run_token:
            _bot.cached = False
            _cache_target_qid = None
            _cache_dl_path = None
            _cache_stage_path = None
            _cache_run_token = None
        s_remove(stage_path, f"{stage_path}.temp")
        await logger(exc)
        return None


async def get_leech_name(url):
    aria2 = get_aria2()
    dinfo = Qbit_c()
    try:
        url = replace_proxy(url)
        downloads = await sync_to_async(aria2.add, url, {"dir": f"{os.getcwd()}/temp"})
        c_time = time.time()
        while True:
            download = await sync_to_async(aria2.get_download, downloads[0].gid)
            download = download.live
            if download.followed_by_ids:
                gid = download.followed_by_ids[0]
                download = await sync_to_async(aria2.get_download, gid)
            if time.time() - c_time > 300:
                dinfo.error = "E408: Getting filename timed out."
                break
            if download.status == "error":
                dinfo.error = "E" + download.error_code + ": " + download.error_message
                break
            if download.name.startswith("[METADATA]") or download.name.endswith(
                ".torrent"
            ):
                await asyncio.sleep(1)
                continue
            if not download.total_length and (
                not (ext := os.path.splitext(download.name)[1]) or "?" in ext
            ):
                await asyncio.sleep(1)
                continue
            if not download.bittorrent:
                file_path = str(download.files[0].path.absolute())
                dir_path = str(download.dir.absolute())
                if not file_path.startswith(dir_path):
                    await asyncio.sleep(1)
                    continue

            dinfo.name = download.name
            break
        await sync_to_async(clean_aria_dl, download)
    except Exception as e:
        dinfo.error = e
        await logger(e)
    return dinfo


async def base_get_torrent(url):
    qinfo = Qbit_c()
    tag = "qb_dl" + str(uuid.uuid4())
    url = replace_proxy(url)
    try:
        qb = await sync_to_async(get_qbclient, True)
        op = await sync_to_async(
            qb.torrents_add,
            url,
            save_path=os.getcwd() + "/temp",
            seeding_time_limit=0,
            is_paused=False,
            tags=tag,
        )
        st = time.time()
        if op.lower() == "ok.":
            tor_info = await sync_to_async(qb.torrents_info, tag=tag)
            if len(tor_info) == 0:
                while True:
                    tor_info = await sync_to_async(qb.torrents_info, tag=tag)
                    if len(tor_info) > 0:
                        break
                    elif time.time() - st >= conf.QBIT_TIMEOUT:
                        qinfo.error = "Failed to add torrent…"
                        return qinfo
                    await asyncio.sleep(1)
        else:
            qinfo.error = "This Torrent already added or unsupported/invalid link/file"
            return qinfo
        if tor_info[0].state == "metaDL":
            st = time.time()
            while True:
                tor_info = await sync_to_async(qb.torrents.info, tag=tag)
                if not tor_info:
                    qinfo.error = "Torrent disappeared while getting metadata…"
                    return qinfo
                if tor_info[0].state != "metaDL":
                    break
                elif time.time() - st >= 360:
                    qinfo.error = "Failed to get metadata…"
                    return qinfo
                await asyncio.sleep(1)
        if tor_info[0].state == "error":
            qinfo.error = "An unknown error occurred."
            return qinfo
        qinfo.hash = tor_info[0].hash
        await sync_to_async(qb.torrents_pause, torrent_hashes=qinfo.hash)
        qinfo.file_list = await get_files_from_torrent(qinfo.hash, tag, qb)
        qinfo.count = len(qinfo.file_list)
        name = (os.path.split(qinfo.file_list[0]))[1] if qinfo.count == 1 else None
        qinfo.name = name or tor_info[0].name
        await rm_torrent_file(qinfo.hash, qb=qb)
        await rm_torrent_tag(tag, qb=qb)
    except Exception as e:
        qinfo.error = e
        await logger(e)
    return qinfo


async def get_torrent(url):
    async with qb_lock:
        return await base_get_torrent(url)


async def cache_dl(check=False, cached=False, active_queue_id=None):
    global _self_cached_qid
    if check:
        has_self = bool(
            _bot.cached and (active_queue_id is None or _self_cached_qid == active_queue_id)
        )
        has_prefetch = bool(
            ((_cache_task is not None and not _cache_task.done()) or _bot.cached)
            and (active_queue_id is None or _cache_target_qid == active_queue_id)
        )
        return bool(has_self or has_prefetch)
    if cached:
        _self_cached_qid = active_queue_id
        _bot.cached = True
        return
    if _cache_task is not None and not _cache_task.done():
        return
    try:
        active_id = active_queue_id or getattr(einfo, "queue_id", None)
        target_pair = None
        async with queue_lock:
            queue = get_queue()
            items = list(queue.items())
            if active_id is not None and active_id in queue:
                candidates = [(k, val) for k, val in items if k != active_id]
            else:
                candidates = items[1:]
            for k, val in candidates:
                try:
                    c_uri = val[2][4][1]
                except (IndexError, KeyError, TypeError):
                    c_uri = None
                if not c_uri:
                    target_pair = (k, val)
                    break
            if not target_pair:
                return
            chat_id, msg_id = target_pair[0]
            filename, u_msg, v = target_pair[1]
        dl = safe_join_under("downloads", filename)
        user, msg = u_msg
        if not msg:
            msg = await tg_gate.execute(
                pyro.get_messages,
                chat_id,
                msg_id,
                max_retries=2,
                max_wait=5.0,
                raise_on_flood=False,
            )
        else:
            msg._client = pyro
        if not msg or getattr(msg, "empty", False) or getattr(msg, "text", None):
            return
        if getattr(msg, "video", None):
            file = msg.video.file_id
        elif getattr(msg, "document", None):
            file = msg.document.file_id
        else:
            return
        _bot.cached = False
        await download2(dl, file, target_qid=target_pair[0])
    except Exception as exc:
        await logger(exc)
        _bot.cached = False


async def progress_for_pyrogram(current, total, bot, ud_type, message, start):
    global _last_progress_edit, _progress_editing
    if not message or tg_gate.is_flooded():
        return
    now = time.time()
    diff = now - start
    msg_key = id(message)
    last_edit = _last_message_edits.get(msg_key, 0.0)
    is_editing = msg_key in _editing_messages or _progress_editing

    interval = float(getattr(conf, "PROGRESS_UPDATE_INTERVAL", 30.0))
    if len(_last_message_edits) > _MAX_LAST_EDIT_ENTRIES:
        stale_cutoff = now - max(interval * 10.0, 600.0)
        for k in [k for k, ts in _last_message_edits.items() if ts < stale_cutoff]:
            _last_message_edits.pop(k, None)
        while len(_last_message_edits) >= _MAX_LAST_EDIT_ENTRIES:
            oldest_k = min(_last_message_edits, key=_last_message_edits.get)
            _last_message_edits.pop(oldest_k, None)
    if (now - last_edit >= interval or current == total) and not is_editing:
        _editing_messages.add(msg_key)
        _progress_editing = True
        _last_message_edits[msg_key] = now
        _last_progress_edit = now
        try:
            percentage = (current * 100 / total) if total > 0 else 0
            status = "downloads" + "/status.json"
            if os.path.exists(status):
                try:
                    with open(status, "r+") as f:
                        statusMsg = json.load(f)
                        if not statusMsg.get("running", True):
                            bot.stop_transmission()
                except Exception:
                    pass
            speed = current / diff if diff > 0 else 0
            remaining_bytes = max(0, total - current)
            eta_sec = (
                int(remaining_bytes / speed)
                if (speed > 0 and total > current)
                else (0 if total > 0 and current >= total else None)
            )
            base_eta, eta_clock = format_eta_value(eta_sec)
            card_text = render_transfer_card(
                title=f"⬇️ {str(ud_type or 'Downloading…').strip().strip('`*')}",
                pct=percentage if total > 0 else None,
                current_str=hbs(current),
                total_str=hbs(total),
                speed_str=hbs(speed),
                eta_base=base_eta,
                eta_clock=eta_clock,
                elapsed_str=time_formatter(diff),
            )
            try:
                if not message.photo:
                    await tg_gate.execute(
                        message.edit_text,
                        text=card_text,
                        parse_mode=normalize_parse_mode("html", is_pyrogram=True),
                        disable_web_page_preview=True,
                        max_wait=0.0 if current != total else 3.0,
                        raise_on_flood=False,
                        max_retries=1,
                        priority=tg_gate.PRIORITY_P3_PROGRESS if current != total else tg_gate.PRIORITY_P1_IMPORTANT,
                    )
                else:
                    await tg_gate.execute(
                        message.edit_caption,
                        caption=card_text,
                        parse_mode=normalize_parse_mode("html", is_pyrogram=True),
                        max_wait=0.0 if current != total else 3.0,
                        raise_on_flood=False,
                        max_retries=1,
                        priority=tg_gate.PRIORITY_P3_PROGRESS if current != total else tg_gate.PRIORITY_P1_IMPORTANT,
                    )
            except pyro_errors.FloodWait as e:
                await tg_gate.record_flood_wait(e.value)
            except Exception:
                pass
        finally:
            _editing_messages.discard(msg_key)
            _progress_editing = False
            if current == total:
                _last_message_edits.pop(msg_key, None)
