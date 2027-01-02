from bot.utils.file_io import file_io
import functools
import os
import re
import shutil
import signal
from collections import OrderedDict
from pathlib import Path

import psutil

from bot import LOGS, asyncio, botStartTime, pyro, pyro_errors, time
from bot.config import _bot
from bot.utils.ani_utils import qparse
from bot.utils.batch_utils import get_batch_list
from bot.utils.bot_utils import (
    decode,
    enc_canceller,
    get_previewer,
    get_queue,
    hbs,
    time_formatter,
    u_cancelled,
)
from bot.utils.bot_utils import encode_info as einfo
from bot.utils.bot_utils import encode_job as ejob
from bot.utils.callback_protocol import (
    extract_callback_identity,
    normalize_callback_data,
    pop_confirmation_token,
    resolve_job_token,
    resolve_nav_panel_owner,
    safe_callback_answer,
)


def _same_user(user_id, target_id) -> bool:
    return (
        user_id is not None
        and target_id is not None
        and not isinstance(user_id, bool)
        and not isinstance(target_id, bool)
        and not hasattr(user_id, "_mock_name")
        and not hasattr(target_id, "_mock_name")
        and user_id == target_id
    )


def _can_navigate_panel(query, user_id, chat_id, msg_id) -> bool:
    if user_is_allowed(user_id):
        return True
    panel_owner = resolve_nav_panel_owner(query, chat_id, msg_id)
    if panel_owner is not None:
        return _same_user(user_id, panel_owner)
    if isinstance(chat_id, int) and not isinstance(chat_id, bool) and chat_id < 0:
        return False
    return True
from bot.utils.log_utils import log, logger
from bot.utils.msg_utils import (
    clean_old_message,
    edit_message,
    extract_chat_id,
    extract_message_id,
    turn,
    user_is_allowed,
    user_is_owner,
)
from bot.utils.os_utils import file_exists, s_remove
from bot.utils.tg_gate import _has_real_attr, tg_gate
from bot.utils.ui_utils import html_escape
from bot.workers.encoders.encode import get_active_encoder, get_all_active_encoders

# Track handled callback query IDs in insertion order to distinguish handled vs unhandled updates
_handled_query_ids: "OrderedDict[object, None]" = OrderedDict()
_recent_client_callbacks: "OrderedDict[tuple, tuple]" = OrderedDict()
_handlers_registered = False


def _extract_query_id(query):
    if query is None:
        return None
    for attr in ("id", "query_id"):
        val = getattr(query, attr, None)
        if val is not None and not isinstance(val, bool) and not (
            hasattr(val, "_mock_name") or hasattr(val, "_spec_class")
        ):
            return val
    q_inner = getattr(query, "query", None)
    if q_inner is not None and not (hasattr(q_inner, "_mock_name") or hasattr(q_inner, "_spec_class")):
        val = getattr(q_inner, "query_id", None)
        if val is not None and not isinstance(val, bool) and not (
            hasattr(val, "_mock_name") or hasattr(val, "_spec_class")
        ):
            return val
    return None


def _is_telethon_query(query) -> bool:
    if query is None:
        return False
    mod = getattr(type(query), "__module__", "") or ""
    if "telethon" in mod.lower():
        return True
    return _has_real_attr(query, "query") and _has_real_attr(query, "sender_id")


def _mark_query_handled(query) -> None:
    if query is None:
        return
    try:
        query._callback_handled = True
    except Exception:
        pass
    q_id = _extract_query_id(query)
    if q_id is not None:
        for key in (q_id, str(q_id)):
            _handled_query_ids[key] = None
            _handled_query_ids.move_to_end(key)
        while len(_handled_query_ids) > 1000:
            _handled_query_ids.popitem(last=False)


def _is_query_handled(query) -> bool:
    if query is None:
        return False
    try:
        inst_dict = object.__getattribute__(query, "__dict__")
        if inst_dict.get("_callback_handled") is True:
            return True
    except AttributeError:
        pass
    q_id = _extract_query_id(query)
    if q_id is not None and (q_id in _handled_query_ids or str(q_id) in _handled_query_ids):
        return True
    return False


def wrap_callback_handler(handler_func, handler_name=None):
    """
    Wrap callback handlers with unified diagnostic logging:
      - [CALLBACK RECEIVED]
      - [CALLBACK HANDLER MATCHED]
      - [CALLBACK COMPLETED] or [CALLBACK FAILED]
    Ensures safe early query acknowledgement and prevents unhandled exceptions from hanging the client spinner.
    """
    name = handler_name or handler_func.__name__

    @functools.wraps(handler_func)
    async def wrapper(*args, **kwargs):
        # Accommodate both (client, query) from Pyrogram and (query,) from Telethon or unit tests
        if len(args) == 1:
            actual_client = pyro
            actual_query = args[0]
            extra_args = ()
        elif len(args) >= 2:
            actual_client = args[0]
            actual_query = args[1]
            extra_args = args[2:]
        else:
            actual_client = pyro
            actual_query = kwargs.get("query") or kwargs.get("e")
            extra_args = ()

        user_id, chat_id, msg_id, data = extract_callback_identity(actual_query)

        # Deduplicate dual-client MTProto delivery when both Telethon and Pyrogram receive the same 64-bit query_id
        q_id = _extract_query_id(actual_query)
        is_tele_q = _is_telethon_query(actual_query)
        if q_id is not None:
            try:
                q_num = int(q_id)
            except (ValueError, TypeError):
                q_num = None
            if q_num is not None and abs(q_num) > (1 << 32):
                dedup_key = (str(q_num), data)
                now_mono = time.monotonic()
                prev = _recent_client_callbacks.get(dedup_key)
                if prev is not None and (now_mono - prev[0]) < 5.0 and prev[1] != is_tele_q:
                    _mark_query_handled(actual_query)
                    LOGS.debug(
                        f"[CALLBACK DEDUP] Skipping duplicate dual-client update data={data} q_id={q_num}"
                    )
                    return None
                _recent_client_callbacks[dedup_key] = (now_mono, is_tele_q)
                _recent_client_callbacks.move_to_end(dedup_key)
                while len(_recent_client_callbacks) > 1000:
                    _recent_client_callbacks.popitem(last=False)

        _mark_query_handled(actual_query)

        client_name = getattr(actual_client, "__class__", type(actual_client)).__name__ if actual_client else "UnknownClient"

        LOGS.debug(
            f"[CALLBACK RECEIVED] client={client_name} user_id={user_id} "
            f"chat_id={chat_id} message_id={msg_id} data={data}"
        )
        LOGS.debug(f"[CALLBACK HANDLER MATCHED] handler={name}")

        try:
            res = await handler_func(actual_client, actual_query, *extra_args, **kwargs)
            LOGS.debug(f"[CALLBACK COMPLETED] data={data} result={res if res is not None else 'ok'}")
            return res
        except Exception:
            import traceback
            tb = traceback.format_exc()
            LOGS.error(
                f"[CALLBACK FAILED]\n"
                f"data={data}\n"
                f"handler={name}\n"
                f"exception={tb}"
            )
            try:
                await safe_callback_answer(actual_query, "Error processing callback", show_alert=True)
            except Exception:
                pass
            raise

    return wrapper


async def _fast_qparse(file_name, v, f, n, use_ani: bool):
    """Run qparse with a tight timeout so callback queries never block or expire on slow AniList calls."""
    if not use_ani:
        return await qparse(file_name, v, f, n, False)
    try:
        return await asyncio.wait_for(qparse(file_name, v, f, n, True), timeout=1.5)
    except (asyncio.TimeoutError, Exception):
        return await qparse(file_name, v, f, n, False)


async def get_next(length, queue, active_key=None):
    try:
        try:
            from bot.workers.auto.pipeline import upload_pipeline

            in_flight_uploads = upload_pipeline.in_flight_qids
        except Exception:
            in_flight_uploads = frozenset()
        items = list(queue.items())
        if active_key is not None and active_key in queue:
            remaining = [v for k, v in items if k != active_key and k not in in_flight_uploads]
        else:
            remaining = [v for k, v in items[1:] if k not in in_flight_uploads]
        if len(remaining) >= 1:
            file_name, _id, v_f = remaining[0]
            v, f, m, n, au = v_f
            next_ = (
                await _fast_qparse(file_name, v, f, n, au[0])
                if m[1].lower() != "batch."
                else "[Batch]: " + file_name
            )
            next_ = (next_[:45] + "…") if len(next_) > 45 else next_
            if len(remaining) >= 2:
                file_name, _id, v_f = remaining[1]
                v, f, m, n, au = v_f
                next2_ = "\n" + (
                    await _fast_qparse(file_name, v, f, n, au[0])
                    if m[1].lower() != "batch."
                    else "[Batch]: " + file_name
                )
                next2_ = (next2_[:45] + "…") if len(next2_) > 45 else next2_
                next2_ = next2_ + f" (+{len(remaining) - 2})" if len(remaining) > 2 else next2_
            else:
                next2_ = ""
            return next_, next2_
    except Exception as _exc:
        log(_exc)
    return None, None


def _resolve_encoder_job(chat_id, msg_id, token: str = ""):
    """Resolve (_id, decode_info, active_encoder) via chat:msg id, compact job token, or live card match."""
    _id = f"{chat_id}:{msg_id}" if (chat_id and msg_id) else None
    req_info = decode(_id) if _id else None
    enc = get_active_encoder(_id) if _id else None

    if (not req_info or enc is None) and token:
        resolved = resolve_job_token(token)
        if resolved:
            _id = resolved
            if not req_info:
                req_info = decode(resolved)
            if enc is None:
                enc = get_active_encoder(resolved)

    if enc is None and req_info and req_info[0] is not None:
        enc = getattr(req_info[0], "_encoder", None)

    if (not req_info or enc is None) and chat_id is not None and msg_id is not None:
        for cand in get_all_active_encoders():
            for msg_obj in (getattr(cand, "event", None), getattr(cand, "log_msg", None)):
                if (
                    msg_obj is not None
                    and extract_chat_id(msg_obj) == chat_id
                    and extract_message_id(msg_obj) == msg_id
                ):
                    enc = cand
                    is_log = msg_obj is getattr(cand, "log_msg", None)
                    cand_id = getattr(cand, "log_enc_id", None) if is_log else getattr(cand, "enc_id", None)
                    if cand_id:
                        _id = cand_id
                        if not req_info:
                            req_info = decode(cand_id)
                    if not req_info and getattr(cand, "enc_id", None):
                        req_info = decode(cand.enc_id)
                    break
            if enc is not None:
                break

    return _id, req_info, enc


#######! ENCODE CALLBACK HANDLERS !#######


@wrap_callback_handler
async def pres(client, e=None):
    try:
        user_id, chat_id, msg_id, data = extract_callback_identity(e)
        token = data.replace("pres", "").strip() if data.startswith("pres") else data.strip()
        _id, req_info, _ = _resolve_encoder_job(chat_id, msg_id, token=token)

        if not req_info:
            if not user_is_allowed(user_id):
                return await safe_callback_answer(e, "You're not allowed to do this!", show_alert=True)
            await safe_callback_answer(e, "Encoding process not found or finished.", show_alert=True)
            return await clean_old_message(e, answer=False)

        process, dl, out, user_id_job, stime = req_info
        if not (user_is_allowed(user_id) or _same_user(user_id, user_id_job)):
            return await safe_callback_answer(e, "You're not allowed to do this!", show_alert=True)
        _dir, ename = os.path.split(out)
        if _dir != "encode":
            ans = f"Muxing:\n{ename}"
            return await safe_callback_answer(e, ans, show_alert=True)

        queue = get_queue()
        length = len(queue)
        ansa = ""
        if await file_io(file_exists, "thumb2.jpg"):
            ansa += "\n\nAnilist thumbnail:\nYes"

        if length > 0:
            active_key = getattr(einfo, "queue_id", None)
            if active_key not in queue:
                active_key = list(queue.keys())[0]
            file_name, q_id, v_f = queue[active_key]
            v, f, m, n, au = v_f
            if m[1].lower() == "batch.":
                _dir, name_ = os.path.split(dl)
                try:
                    nxt_, left = await asyncio.wait_for(
                        get_batch_list(
                            exclude=name_, limit=2, v=v, f=f, get_nleft=True,
                            queue_id=active_key,
                            exclude_index=getattr(einfo, "select", None) if getattr(einfo, "queue_id", None) == active_key else None,
                        ),
                        timeout=1.5,
                    )
                except (asyncio.TimeoutError, Exception):
                    nxt_, left = [], 0
                if len(nxt_) == 0:
                    next_, next2_ = await get_next(length, queue, active_key=active_key)
                elif len(nxt_) == 1:
                    next_, next2_ = nxt_[0], ""
                    length = 2
                else:
                    next_, next2_ = nxt_
                    next_ += "\n"
                    next2_ += f" (+{left})" if left else ""
                    length = left + 3 if left else 3
            else:
                next_, next2_ = await get_next(length, queue, active_key=active_key)
            if next_:
                ansa += f"\n\nNext up:\n{next_}{next2_}\n\nRemains:- {length - 1}"

        ansa = ansa or "Wow such emptiness 🐱."
        await safe_callback_answer(e, ansa, show_alert=True, cache_time=0)
    except Exception as exc:
        await logger(exc)
        ansa = "YIKES:\n" + str(exc)
        await safe_callback_answer(e, ansa, show_alert=True)


async def _skip_impl(client, e=None, skip_jobs=False):
    user_id, chat_id, msg_id, data = extract_callback_identity(e)
    prefix = "jskip" if (skip_jobs or data.startswith("jskip")) else "skip"
    token = data.replace(prefix, "").strip()
    _id, req_info, resolved_enc = _resolve_encoder_job(chat_id, msg_id, token=token)

    if not req_info:
        if not user_is_allowed(user_id):
            return await safe_callback_answer(e, "You're not allowed to do this!", show_alert=True)
        await safe_callback_answer(e, "Job not found or already cancelled.", show_alert=True)
        return await clean_old_message(e, answer=False)

    process, dl, en, job_user_id, stime = req_info
    if not (user_is_owner(user_id) or _same_user(user_id, job_user_id)):
        ans = "You're not allowed to do this!"
        return await safe_callback_answer(e, ans, show_alert=True)

    if not process:
        await safe_callback_answer(e, "Cancelling…", show_alert=False)
        if _id and _id not in u_cancelled():
            u_cancelled().append(_id)
            while len(u_cancelled()) > 512:
                u_cancelled().pop(0)
        return await clean_old_message(e, answer=False)

    ans = "Cancelling encoding and all pending jobs, please wait…" if skip_jobs else "Cancelling encoding please wait…"
    await safe_callback_answer(e, ans, show_alert=False)

    if skip_jobs:
        if ejob.id == _id:
            ejob.complete()
            _bot.cached = False

    active_enc = resolved_enc or get_active_encoder(_id) or getattr(process, "_encoder", None)
    if active_enc and getattr(active_enc, "_is_paused", False):
        try:
            active_enc.resume()
        except Exception:
            pass

    # Terminate process group safely
    if hasattr(os, "getpgid") and hasattr(os, "killpg"):
        try:
            pgid = os.getpgid(process.pid)
            os.killpg(pgid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                process.kill()
            except Exception:
                pass
    else:
        try:
            process.kill()
        except Exception:
            pass

    await file_io(s_remove, en)
    enc_canceller().update({_id: user_id})
    return


@wrap_callback_handler
async def skip(client, e=None, skip_jobs=False):
    return await _skip_impl(client, e, skip_jobs=skip_jobs)


@wrap_callback_handler
async def skip_jobs(client, e=None):
    return await _skip_impl(client, e, skip_jobs=True)


async def _toggle_encode_pause(client, query, pause_action: bool):
    user_id, chat_id, msg_id, data = extract_callback_identity(query)
    if not user_is_owner(user_id):
        return await safe_callback_answer(query, "You're not allowed to do this!", show_alert=True)

    prefix = "epause" if pause_action else "eresume"
    is_force = False
    if not pause_action and data.startswith("eresume_force_"):
        is_force = True
        token = data[len("eresume_force_"):].strip()
    else:
        token = data[len(prefix):].strip() if data.startswith(prefix) else ""
    _, _, enc = _resolve_encoder_job(chat_id, msg_id, token=token)

    if enc is None or getattr(enc, "process", None) is None or enc.process.returncode is not None:
        return await safe_callback_answer(query, "Encoding process not found or finished.", show_alert=True)

    if pause_action:
        toggled = enc.pause()
        msg_txt = "⏸ FFmpeg paused." if toggled else "Could not pause FFmpeg."
        should_refresh = toggled
    else:
        win_closed = False
        try:
            from bot.workers.auto.schedule import is_encode_window_closed

            win_closed = is_encode_window_closed()
        except Exception:
            win_closed = False

        overridden = False
        if win_closed and getattr(enc, "_is_paused", False):
            now_m = time.monotonic()
            confirm_until = float(getattr(enc, "_window_resume_confirm_until", 0.0) or 0.0)
            if not is_force and now_m > confirm_until:
                enc._window_resume_confirm_until = now_m + 30.0
                cfg = getattr(_bot, "encode_window", None)
                if isinstance(cfg, dict) and cfg.get("start") and cfg.get("end"):
                    win_lbl = f"{cfg.get('start')}–{cfg.get('end')}"
                else:
                    win_lbl = "outside active hours"
                return await safe_callback_answer(
                    query,
                    f"⏸ Encode window is CLOSED ({win_lbl}). Tap ▶️ Resume again within 30s to override and resume anyway (or use /window off).",
                    show_alert=True,
                )
            overridden = True

        toggled = enc.resume()
        if toggled:
            if overridden:
                enc._window_override = True
                msg_txt = "▶️ FFmpeg resumed (window override active)."
            else:
                msg_txt = "▶️ FFmpeg resumed."
        elif getattr(enc, "_is_paused", False):
            msg_txt = "Could not resume FFmpeg."
        else:
            msg_txt = "FFmpeg is not paused."
        should_refresh = toggled or (not getattr(enc, "_is_paused", False))

    await safe_callback_answer(query, msg_txt, show_alert=not toggled)
    if should_refresh:
        await enc.refresh_progress_card()


@wrap_callback_handler
async def epause_callback(client, query):
    return await _toggle_encode_pause(client, query, pause_action=True)


@wrap_callback_handler
async def eresume_callback(client, query):
    return await _toggle_encode_pause(client, query, pause_action=False)


@wrap_callback_handler
async def stats(client, e=None):
    try:
        user_id, chat_id, msg_id, data = extract_callback_identity(e)

        # Check pattern_match for tag if present (Telethon regex or mocks)
        tag = ""
        if hasattr(e, "pattern_match") and e.pattern_match:
            try:
                pm = e.pattern_match
                if hasattr(pm, "group"):
                    try:
                        g = pm.group(1)
                    except Exception:
                        g = pm.group()
                    if g is not None and not hasattr(g, "_mock_name"):
                        tag = g.decode("utf-8", errors="replace").strip() if isinstance(g, bytes) else str(g).strip()
            except Exception:
                pass
        if not tag and data:
            tag = data.replace("stats", "").strip()

        m_tag = re.match(r"^(\d+)(?:_(.+))?$", tag)
        if m_tag:
            stat_kind, stat_token = m_tag.group(1), (m_tag.group(2) or "").strip()
        else:
            stat_kind = tag
            stat_token = tag if (tag and tag not in ("0", "1", "2")) else ""

        _id, req_info, resolved_enc = _resolve_encoder_job(chat_id, msg_id, token=stat_token)

        if not req_info and not (resolved_enc and getattr(resolved_enc, "_output_file", None)):
            if not user_is_allowed(user_id):
                return await safe_callback_answer(e, "You're not allowed to do this!", show_alert=True)
            await safe_callback_answer(e, "Encoding process not found or finished.", show_alert=True)
            return await clean_old_message(e, answer=False)

        if req_info:
            process, dl, out, job_user_id, stime = req_info
        else:
            process = getattr(resolved_enc, "process", None)
            dl = getattr(resolved_enc, "_input_file", None) or ""
            out = getattr(resolved_enc, "_output_file", None) or ""
            job_user_id = getattr(resolved_enc, "user_id", None)
            stime = getattr(resolved_enc, "_start_time", None) or time.time()

        is_owner_or_allowed = user_is_allowed(user_id) or (
            stat_kind not in ("1", "2") and _same_user(user_id, job_user_id)
        )
        if not is_owner_or_allowed:
            return await safe_callback_answer(e, "You're not allowed to do this!", show_alert=True)
        active_encoder = resolved_enc or get_active_encoder(_id) or getattr(process, "_encoder", None)
        ot = hbs(int((await file_io(Path(out).stat)).st_size)) if out and await file_io(Path(out).is_file) else "0B"
        ov = hbs(int((await file_io(Path(dl).stat)).st_size)) if dl and await file_io(Path(dl).is_file) else "0B"
        _dir, name = os.path.split(dl)
        input_name = (name[:45] + "…") if len(name) > 45 else name
        currentTime = time_formatter(time.time() - botStartTime)
        total, used, free = await file_io(shutil.disk_usage, ".")
        total = hbs(total)
        used = hbs(used)
        free = hbs(free)
        elapsed = time_formatter(time.time() - stime)
        cpuUsage = psutil.cpu_percent(interval=0.0)

        if stat_kind == "0":
            if active_encoder:
                ans = active_encoder.get_progress_summary()
            else:
                ans = f"Downloaded:\n{ov}\n\nFileName:\n{input_name}\n\nEncoded:\n{ot}\n\nElapsed time:\n{elapsed}"
        elif stat_kind == "1":
            ans = f"CPU: {cpuUsage}%\n\nTotal Disk Space:\n{total}\n\nBot Uptime:\n{currentTime}\n\nUsed: {used}  Free: {free}"
        elif stat_kind == "2":
            if active_encoder:
                ans = f"CPU: {cpuUsage}% | Free: {free}\n{active_encoder.get_progress_summary()}"
            else:
                ans = f"CPU: {cpuUsage}%\n\nTotal Disk Space:\n{total}\n\nDownloaded:\n{ov}\n\nEncoded:\n{ot}\n\nElapsed:\n{elapsed}\n\nBot Uptime:\n{currentTime}\n\nUsed: {used}  Free: {free}"
        else:
            ans = active_encoder.get_progress_summary() if active_encoder else f"Downloaded: {ov} | Encoded: {ot}"

        await safe_callback_answer(e, ans, show_alert=True)
    except Exception as exc:
        await logger(exc)
        currentTime = time_formatter(time.time() - botStartTime)
        total, used, free = await file_io(shutil.disk_usage, ".")
        total = hbs(total)
        info = f"Error 506: An unknown error occurred ({exc}).\n\nOther Info\n═══════════\nBot Uptime: {currentTime}\n\nTotal Disk Space: {total}"
        await safe_callback_answer(e, info, show_alert=True)


#######! DOWNLOAD CALLBACK HANDLERS !#######


@wrap_callback_handler
async def dl_stat(client, query):
    try:
        user_id, chat_id, msg_id, data = extract_callback_identity(query)
        if chat_id is None or msg_id is None:
            return await safe_callback_answer(query, "Message expired or details unavailable.", show_alert=True)

        _id = f"{chat_id}:{msg_id}"
        req_info = decode(_id)
        if not req_info:
            if not user_is_allowed(user_id):
                return await safe_callback_answer(query, "You're not allowed to do this!", show_alert=True)
            await safe_callback_answer(query, "Download not found or already completed.", show_alert=True)
            return await clean_old_message(query, answer=False)

        d = req_info[0]
        if not (user_is_allowed(user_id) or _same_user(user_id, getattr(d, "sender", None))):
            return await safe_callback_answer(query, "You're not allowed to do this!", show_alert=True)
        dl = getattr(d, "path", "")
        if await file_io(file_exists, dl):
            dls = dl
        elif await file_io(file_exists, dls := (dl + ".!qB")):
            pass
        else:
            dls = f"{dl}.temp"

        raw_fname = getattr(d, "file_name", "") or ""
        file_name = (os.path.split(raw_fname))[1]
        ov = hbs(int((await file_io(Path(dls).stat)).st_size)) if await file_io(file_exists, dls) else "0B"
        queue = get_queue()
        if queue:
            active_key = getattr(einfo, "queue_id", None)
            if active_key not in queue:
                active_key = list(queue.keys())[0]
            ver, fil, mode, n, au = queue[active_key][2]
            q = await qparse(file_name, ver, fil, n, au[0])
        else:
            q = file_name

        elapsed = time_formatter(time.time() - getattr(d, "time", time.time()))
        ans = f"➡️:\n{q}\n\n{'Current ' if not getattr(d, 'uri', None) else ''}Size:\n{ov}\n\nElapsed time:\n{elapsed}"
        await safe_callback_answer(query, ans, show_alert=True, cache_time=0)
    except Exception as _exc:
        await logger(_exc)
        await safe_callback_answer(query, "Yikes 😬", show_alert=True, cache_time=0)


@wrap_callback_handler
async def download_button_callback(client, callback_query):
    try:
        user_id, chat_id, msg_id, data = extract_callback_identity(callback_query)
        if chat_id is None or msg_id is None:
            return await safe_callback_answer(callback_query, "Message expired or details unavailable.", show_alert=True)

        _id = f"{chat_id}:{msg_id}"
        req_info = decode(_id)
        if not req_info:
            if not user_is_allowed(user_id):
                return await safe_callback_answer(callback_query, "You're not allowed to do this!", show_alert=True)
            await safe_callback_answer(callback_query, "Download not found or already completed.", show_alert=True)
            return await clean_old_message(callback_query, answer=False)

        d = req_info[0]
        sender_id = getattr(d, "sender", None)
        if not (user_is_owner(user_id) or _same_user(user_id, sender_id)):
            return await safe_callback_answer(callback_query, "You're not allowed to do this!", show_alert=True)

        await safe_callback_answer(callback_query, "Cancelling download please wait…", show_alert=False)
        d.is_cancelled = True
        d.canceller = getattr(callback_query, "from_user", None) or user_id
    except Exception as _exc:
        await logger(_exc)
        await safe_callback_answer(callback_query, "Error processing callback.", show_alert=True)


@wrap_callback_handler
async def v_info(client, query):
    try:
        user_id, chat_id, msg_id, data = extract_callback_identity(query)
        if chat_id is None or msg_id is None:
            return await safe_callback_answer(query, "Message expired or details unavailable.", show_alert=True)

        _id = f"{chat_id}:{msg_id}"
        req_info = decode(_id)
        if not req_info:
            if not user_is_allowed(user_id):
                return await safe_callback_answer(query, "You're not allowed to do this!", show_alert=True)
            await safe_callback_answer(query, "Download not found or already completed.", show_alert=True)
            return await clean_old_message(query, answer=False)

        d = req_info[0]
        sender_id = getattr(d, "sender", None)
        if not (user_is_owner(user_id) or _same_user(user_id, sender_id)):
            return await safe_callback_answer(query, "You're not allowed to do this!", show_alert=True)

        await safe_callback_answer(query, "Please wait…", show_alert=False)
        d.display_dl_info = True
    except Exception as _exc:
        await logger(_exc)
        await safe_callback_answer(query, "Error processing callback.", show_alert=True)


@wrap_callback_handler
async def back(client, query):
    try:
        user_id, chat_id, msg_id, data = extract_callback_identity(query)
        if chat_id is None or msg_id is None:
            return await safe_callback_answer(query, "Message expired or details unavailable.", show_alert=True)

        _id = f"{chat_id}:{msg_id}"
        req_info = decode(_id)
        if not req_info:
            if not user_is_allowed(user_id):
                return await safe_callback_answer(query, "You're not allowed to do this!", show_alert=True)
            await safe_callback_answer(query, "Download not found or already completed.", show_alert=True)
            return await clean_old_message(query, answer=False)

        d = req_info[0]
        sender_id = getattr(d, "sender", None)
        if not (user_is_owner(user_id) or _same_user(user_id, sender_id)):
            return await safe_callback_answer(query, "You're not allowed to do this!", show_alert=True)

        await safe_callback_answer(query, "Please wait…", show_alert=False)
        d.display_dl_info = False
    except Exception as _exc:
        await logger(_exc)
        await safe_callback_answer(query, "Error processing callback.", show_alert=True)


#######! UPLOAD CALLBACK HANDLERS !#######


@wrap_callback_handler
async def upload_button_callback(client, callback_query):
    try:
        user_id, chat_id, msg_id, data = extract_callback_identity(callback_query)
        if chat_id is None or msg_id is None:
            return await safe_callback_answer(callback_query, "Message expired or details unavailable.", show_alert=True)

        _id = f"{chat_id}:{msg_id}"
        req_info = decode(_id)
        if not req_info:
            if not user_is_allowed(user_id):
                return await safe_callback_answer(callback_query, "You're not allowed to do this!", show_alert=True)
            await safe_callback_answer(callback_query, "Upload not found or already completed.", show_alert=True)
            return await clean_old_message(callback_query, answer=False)

        d = req_info[0]
        sender_id = getattr(d, "sender", None)
        if not (user_is_owner(user_id) or _same_user(user_id, sender_id)):
            return await safe_callback_answer(callback_query, "You're not allowed to do this!", show_alert=True)

        await safe_callback_answer(callback_query, "Cancelling upload please wait…", show_alert=False)
        d.is_cancelled = True
        d.canceller = user_id
        if _id not in u_cancelled():
            u_cancelled().append(_id)
            while len(u_cancelled()) > 512:
                u_cancelled().pop(0)
    except Exception as _exc:
        await logger(_exc)
        await safe_callback_answer(callback_query, "Error processing callback.", show_alert=True)


#######! TURN CALLBACK HANDLERS !#######


@wrap_callback_handler
async def cancel_turn_callback(client, query):
    try:
        user_id, chat_id, msg_id, data = extract_callback_identity(query)
        if not user_is_owner(user_id):
            return await safe_callback_answer(query, "You're not allowed to do this!", show_alert=True)
        parts = data.split()
        turn_id = parts[1] if len(parts) > 1 else None

        if not turn_id or not turn(turn_id):
            await safe_callback_answer(query, "Turn expired or completed.", show_alert=True)
            return await clean_old_message(query, answer=False)

        await safe_callback_answer(query, "Cancelling…", show_alert=False)
        try:
            turn().remove(turn_id)
        except ValueError:
            pass

        if hasattr(query, "message") and query.message is not None:
            await tg_gate.execute(query.message.delete, max_retries=1, raise_on_flood=False)
        elif hasattr(query, "delete"):
            await tg_gate.execute(query.delete, max_retries=1, raise_on_flood=False)
    except Exception as e:
        await logger(e)
        await safe_callback_answer(query, f"Error: {e}", show_alert=True)


#######! NAVIGATION & STUFF CALLBACK HANDLERS !#######


@wrap_callback_handler
async def ihelp_callback(client, query):
    user_id, chat_id, msg_id, _ = extract_callback_identity(query)
    if not _can_navigate_panel(query, user_id, chat_id, msg_id):
        return await safe_callback_answer(query, "You're not allowed to do this!", show_alert=True)
    await safe_callback_answer(query)
    from bot.workers.handlers.stuff import ihelp as stuff_ihelp
    await stuff_ihelp(query)


_ICMD_TAB_TOASTS = {
    "queue": "📋 Queue & Encode",
    "media": "📋 Media Tools",
    "config": "📋 Presets & Filters",
    "admin": "📋 RSS & Admin",
    "all": "📋 All Commands",
}


@wrap_callback_handler
async def icommands_callback(client, query):
    user_id, _, _, data = extract_callback_identity(query)
    if not user_is_allowed(user_id):
        return await safe_callback_answer(query, "You're not allowed to do this!", show_alert=True)
    tab = data.replace("icmd_", "", 1).strip() if data.startswith("icmd_") else "queue"
    toast = _ICMD_TAB_TOASTS.get(tab, "") if data.startswith("icmd_") else ""
    await safe_callback_answer(query, toast)
    from bot.workers.handlers.stuff import icommands as stuff_icommands
    await stuff_icommands(query, tab=tab)


@wrap_callback_handler
async def beck_callback(client, query):
    user_id, chat_id, msg_id, _ = extract_callback_identity(query)
    if not _can_navigate_panel(query, user_id, chat_id, msg_id):
        return await safe_callback_answer(query, "You're not allowed to do this!", show_alert=True)
    await safe_callback_answer(query)
    from bot.workers.handlers.stuff import beck as stuff_beck
    await stuff_beck(query)


@wrap_callback_handler
async def turn_page_callback(client, query):
    user_id, _, _, _ = extract_callback_identity(query)
    if not user_is_allowed(user_id):
        return await safe_callback_answer(query, "You're not allowed to do this!", show_alert=True)
    from bot.utils.queue_utils import turn_page
    await turn_page(query)


@wrap_callback_handler
async def preview_actions_callback(client, query):
    user_id, _, _, _ = extract_callback_identity(query)
    if not (user_is_owner(user_id) or _same_user(user_id, get_previewer())):
        return await safe_callback_answer(query, "You're not allowed to do this!", show_alert=True)
    from bot.utils.batch_utils import preview_actions
    await preview_actions(query)


@wrap_callback_handler
async def crftest_apply_callback(client, query):
    from bot.workers.handlers.media_tools import apply_crftest_callback
    await apply_crftest_callback(client, query)


@wrap_callback_handler
async def crftest_dismiss_callback(client, query):
    from bot.workers.handlers.media_tools import dismiss_crftest_callback
    await dismiss_crftest_callback(client, query)


@wrap_callback_handler
async def estimator_callback(client, query):
    from bot.workers.handlers.media_tools import estimator_action_callback
    await estimator_action_callback(client, query)


@wrap_callback_handler
async def tracks_picker_callback(client, query):
    from bot.workers.handlers.media_tools import tracks_callback
    await tracks_callback(client, query)


@wrap_callback_handler
async def disk_tools_callback(client, query):
    from bot.workers.handlers.media_tools import disk_callback
    await disk_callback(client, query)


@wrap_callback_handler
async def failed_jobs_callback(client, query):
    from bot.workers.handlers.media_tools import failed_callback
    await failed_callback(client, query)


@wrap_callback_handler
async def preset_tools_callback(client, query):
    from bot.workers.handlers.manage import preset_callback
    await preset_callback(client, query)


_retry_tokens = OrderedDict()


def retry_buttons(item, message):
    import secrets

    from bot.utils.ui_utils import ui_button
    from bot.workers.auto.transcode_retry import can_quick_codec_retry

    if not can_quick_codec_retry(item):
        return []
    now = time.monotonic()
    while _retry_tokens and (len(_retry_tokens) >= 256 or next(iter(_retry_tokens.values()))[0] <= now):
        _retry_tokens.popitem(last=False)
    token = secrets.token_urlsafe(12)
    _retry_tokens[token] = (now + 1800, extract_chat_id(message), extract_message_id(message), item)
    return [[ui_button("Retry +2 CRF", data=f"rjob_c_{token}"),
             ui_button("Retry Remux", data=f"rjob_m_{token}")],
            [ui_button("Retry hevc720_railway", data=f"rjob_p_{token}")]]


async def retry_notice(item, notices=(), *, can_retry=True):
    from wzgram.enums import ParseMode

    from bot.config import conf
    from bot.utils.msg_utils import convert_buttons_to_pyrogram

    from bot.workers.auto.transcode_retry import can_quick_codec_retry, failure_playbook

    can_retry = can_retry and can_quick_codec_retry(item)
    for target in notices if can_retry else ():
        if target and extract_chat_id(target) and extract_message_id(target):
            try:
                await tg_gate.execute(
                    pyro.edit_message_reply_markup, extract_chat_id(target), extract_message_id(target),
                    reply_markup=convert_buttons_to_pyrogram(retry_buttons(item, target)),
                )
            except (OSError, ValueError, RuntimeError, pyro_errors.RPCError) as exc:
                LOGS.warning("Retry controls unavailable: %s", exc)
    playbook = failure_playbook(item)
    text = (
        f"Failed · {html_escape(item['name'][:160])}\n"
        f"<code>{playbook['recovery_category']}</code>\n{playbook['recovery_action']}"
    )
    for owner in conf.OWNER.split():
        try:
            message = await tg_gate.execute(pyro.send_message, int(owner), text, parse_mode=ParseMode.HTML)
            if message and can_retry:
                await tg_gate.execute(message.edit_reply_markup, convert_buttons_to_pyrogram(retry_buttons(item, message)))
        except (OSError, RuntimeError, ValueError, pyro_errors.RPCError) as exc:
            LOGS.exception("Could not send retry controls: %s", exc)


async def retry_job(user, chat, mid, data):
    import copy

    from bot import batch_lock, config_lock, queue_lock
    from bot.utils.batch_utils import retry_needs_batch_selection
    from bot.utils.db_utils import save2db
    from bot.utils.queue_utils import QUEUE_SAVE_ERROR, QueueSnapshot, RetrySettlementUnconfirmed, bump_queue_version, get_protected_qids
    from bot.workers.handlers.queue import (
        _insert_queue_item_with_priority,
        sync_active_queue_uids,
    )

    if not user_is_owner(user):
        return "Owner only."
    _, action, token = (data.split("_", 2) + ["", ""])[:3]
    stale = "Expired or stale retry."
    async with queue_lock, batch_lock, config_lock:
        saved = _retry_tokens.get(token)
        if not saved or saved[0] <= time.monotonic() or not mid or not chat or saved[1:3] != (chat, mid):
            return stale
        item = saved[3]
        qid, entry = item["queue_id"], item["job_entry"]
        queue = get_queue()
        if (
            not entry or qid in queue or qid in get_protected_qids(queue)
            or _bot.shutting_down or not any(i is item for i in _bot.failed_jobs)
        ):
            return stale
        from bot.workers.auto.transcode_retry import can_quick_codec_retry
        if not can_quick_codec_retry(item):
            return "Source authorization or replacement required. Use /failed for manual recovery after fixing the source."
        if retry_needs_batch_selection(qid, entry):
            return "Batch file selection is missing. Re-add the torrent and select its files."
        from bot.utils.web_subs import retry_metadata
        meta = await asyncio.to_thread(retry_metadata, copy.deepcopy(item.get("queue_meta") or {}))
        for key in ("retry", "skip", "retry_crf", "target_size", "target_size_bytes"):
            meta.pop(key, None)
        if action == "c":
            crf = meta.get("crf")
            ceiling = 63 if "av1" in str(meta.get("retry_codec")) else 51
            if type(crf) not in (int, float) or not 0 <= crf <= ceiling - 2:
                return "No usable CRF. Choose Remux or Railway."
            meta["retry_crf"] = crf + 2
        elif action == "m":
            meta["skip"] = "copy"
        elif action == "p":
            meta["preset"] = "hevc720_railway"
        else:
            return stale
        before = QueueSnapshot()
        _bot.queue_meta[qid] = meta
        _insert_queue_item_with_priority(queue, qid, copy.deepcopy(entry), meta.get("priority", 1), _bot.queue_meta)
        try:
            saved = await before.persist_retry(save2db, {id(item)})
        except RetrySettlementUnconfirmed as exc:
            return str(exc)
        if not saved:
            return QUEUE_SAVE_ERROR
        _retry_tokens.pop(token, None)
        sync_active_queue_uids()
        bump_queue_version()
    return "Retry queued."


@wrap_callback_handler
async def retry_job_callback(client, query):
    result = await retry_job(*extract_callback_identity(query))
    await safe_callback_answer(query, result, show_alert=True)


@wrap_callback_handler
async def stall_watchdog_callback(client, query):
    """Handle `stl_r_`, `stl_s_`, `stl_w_` stalled-encode watchdog actions."""
    user_id, chat_id, msg_id, data = extract_callback_identity(query)
    parts = str(data or "").split("_", 2)
    if len(parts) < 3 or parts[1] not in ("r", "s", "w"):
        return await safe_callback_answer(query, "Unknown watchdog action.", show_alert=True)

    act_code, tok_raw = parts[1], parts[2]
    if ":" in tok_raw:
        tok, req_nonce = tok_raw.rsplit(":", 1)
    else:
        tok, req_nonce = tok_raw, None

    _, req_info, enc = _resolve_encoder_job(chat_id, msg_id, token=tok)
    job_sender_id = getattr(enc, "user_id", None)
    if job_sender_id is None and req_info:
        job_sender_id = req_info[3]
    if not (user_is_owner(user_id) or _same_user(user_id, job_sender_id)):
        return await safe_callback_answer(
            query, "Only the owner or job submitter can control this encode.", show_alert=True
        )
    if enc is None or getattr(enc, "process", None) is None or enc.process.returncode is not None:
        await safe_callback_answer(query, "Encode process already finished.", show_alert=True)
        await edit_message(
            query,
            "<b>ℹ️ Watchdog Notice Expired</b> (process already finished).",
            buttons=[],
            force=True,
            min_interval=0.0,
            parse_mode="html",
        )
        return

    cur_nonce = getattr(enc, "_attempt_nonce", None)
    if req_nonce is not None and cur_nonce and req_nonce != cur_nonce:
        await safe_callback_answer(query, "Stale watchdog alert (a newer attempt is running).", show_alert=True)
        await edit_message(
            query,
            "<b>ℹ️ Watchdog Notice Expired</b> (a newer encode attempt is already running).",
            buttons=[],
            force=True,
            min_interval=0.0,
            parse_mode="html",
        )
        return

    action_map = {"r": "retry", "s": "skip", "w": "wait"}
    act = action_map[act_code]
    short_ack = {"retry": "Retrying stalled encode…", "skip": "Skipping stalled job…", "wait": "Snoozed 10m."}[act]
    await safe_callback_answer(query, short_ack)

    # Clear buttons BEFORE awaiting _force_kill() so double-taps cannot kill a newly-spawned retry attempt
    if act in ("retry", "skip"):
        pending_html = (
            "🔁 <b>Killing stalled FFmpeg and retrying job…</b>"
            if act == "retry"
            else "⏭ <b>Stopping and skipping stalled job…</b>"
        )
        await edit_message(
            query,
            pending_html,
            buttons=[],
            force=True,
            min_interval=0.0,
            parse_mode="html",
        )

    status_html = await enc.handle_stall_action(act, canceller=user_id)
    if act == "wait" or act == "skip":
        await edit_message(
            query,
            status_html,
            buttons=[],
            force=True,
            min_interval=0.0,
            parse_mode="html",
        )


#######! FALLBACK PROBE !#######


@wrap_callback_handler
async def confirm_yes_callback(client, query):
    """Execute a 2-step confirmed destructive action (requester-locked, 60s TTL)."""
    user_id, _, _, data = extract_callback_identity(query)
    if not user_is_allowed(user_id):
        return await safe_callback_answer(query, "You're not allowed to do this!", show_alert=True)

    token = data[len("cfmy_"):].strip()
    entry, status = pop_confirmation_token(token, user_id)
    if status == "forbidden":
        return await safe_callback_answer(
            query, "Only the user who ran this command can confirm it!", show_alert=True
        )
    if status in ("expired", "missing") or entry is None:
        await safe_callback_answer(
            query, "Confirmation expired or already used. Re-run the command.", show_alert=True
        )
        await edit_message(
            query,
            "<b>⏱ Confirmation expired.</b> Re-run the command if still needed.",
            buttons=[],
            force=True,
            min_interval=0.0,
            parse_mode="html",
        )
        return

    on_confirm = entry.get("on_confirm")
    if entry.get("user_id") is not None and int(entry["user_id"]) != int(user_id):
        return await safe_callback_answer(query, "Confirmation requester mismatch.", show_alert=True)
    await safe_callback_answer(query, "Confirmed! Executing…", show_alert=False)
    try:
        if callable(on_confirm):
            await on_confirm(query, entry)
    except Exception as exc:
        await logger(exc)
        await edit_message(
            query,
            f"<b>🚨 Action Failed:</b> <code>{html_escape(str(exc))}</code>",
            buttons=[],
            force=True,
            min_interval=0.0,
            parse_mode="html",
        )


@wrap_callback_handler
async def confirm_no_callback(client, query):
    """Cancel a pending 2-step confirmation."""
    user_id, _, _, data = extract_callback_identity(query)
    if not user_is_allowed(user_id):
        return await safe_callback_answer(query, "You're not allowed to do this!", show_alert=True)

    token = data[len("cfmn_"):].strip()
    _, status = pop_confirmation_token(token, user_id)
    if status == "forbidden":
        return await safe_callback_answer(
            query, "Only the user who ran this command can cancel this prompt!", show_alert=True
        )
    if status in ("expired", "missing"):
        await safe_callback_answer(query, "Prompt already expired.")
    else:
        await safe_callback_answer(query, "Cancelled.")
    await edit_message(
        query,
        "<b>❎ Cancelled.</b>",
        buttons=[],
        force=True,
        min_interval=0.0,
        parse_mode="html",
    )


@wrap_callback_handler
async def flex_tools_callback(client, query):
    from bot.workers.handlers.media_tools import flex_callback

    await flex_callback(client, query)


@wrap_callback_handler
async def settings_panel_callback(client, query):
    """Handle `cfg_*` live /settings control panel callbacks."""
    from bot.workers.handlers.settings import handle_settings_callback

    await handle_settings_callback(client, query)


@wrap_callback_handler
async def queue_manage_callback(client, query):
    """Handle `qm_*` interactive /queue manager callbacks."""
    from bot.utils.queue_utils import handle_queue_manage_callback

    await handle_queue_manage_callback(client, query)


@wrap_callback_handler
async def history_stats_callback(client, query):
    """Handle `hst_*` /history stats timeframe tabs and chart rendering."""
    from bot.workers.handlers.media_tools import handle_history_stats_callback

    await handle_history_stats_callback(client, query)


@wrap_callback_handler
async def autorule_proposal_callback(client, query):
    from bot.workers.handlers.automation import autorule_preview_callback

    await autorule_preview_callback(client, query)


@wrap_callback_handler
async def queue_view_callback(client, query):
    from bot.workers.handlers.queue import saved_queue_view_callback

    await saved_queue_view_callback(client, query)


@wrap_callback_handler
async def qfilter_actions_callback(client, query):
    """Handle `qf_*` /qfilter bulk promote/delete callbacks."""
    from bot.workers.handlers.queue import qfilter_callback

    await qfilter_callback(client, query)


@wrap_callback_handler
async def dup_force_enqueue_callback(client, query):
    """Handle `dupf_*` Force Enqueue callback on duplicate detection cards."""
    from bot.workers.handlers.queue import dup_force_callback

    await dup_force_callback(client, query)


@wrap_callback_handler
async def yt_collection_callback(client, query):
    """Handle `ytc_*` confirmation callbacks for yt-dlp playlist/profile previews."""
    from bot.workers.handlers.queue import yt_collection_callback as _handler

    await _handler(client, query)


@wrap_callback_handler
async def health_panel_callback(client, query):
    """Handle `hlth_*` live /health dashboard Refresh callback."""
    from bot.workers.handlers.stuff import health_callback

    await health_callback(client, query)


@wrap_callback_handler
async def noop_callback(client, query):
    user_id, chat_id, msg_id, _ = extract_callback_identity(query)
    LOGS.warning(
        f"[CALLBACK NOOP] user_id={user_id} chat_id={chat_id} message_id={msg_id}"
    )
    await safe_callback_answer(query)


async def fallback_callback_handler(client, query):
    if _is_query_handled(query):
        return

    user_id, chat_id, msg_id, data = extract_callback_identity(query)
    LOGS.warning(
        f"[CALLBACK UNHANDLED]\n"
        f"data={data}\n"
        f"user_id={user_id}\n"
        f"chat_id={chat_id}\n"
        f"message_id={msg_id}"
    )
    await safe_callback_answer(query, "Action unrecognized or expired.", show_alert=False)


#######! REGISTRATION & TELETHON DISPATCHER !#######


def _resolve_callback_handler(data: str):
    if data.startswith("stats"):
        return stats
    if data.startswith("pres"):
        return pres
    if data.startswith("jskip"):
        return skip_jobs
    if data.startswith("skip"):
        return skip
    if data.startswith("epause"):
        return epause_callback
    if data.startswith("eresume"):
        return eresume_callback
    if data.startswith("cancel_download"):
        return download_button_callback
    if data.startswith("dl_info"):
        return v_info
    if data.startswith("back"):
        return back
    if data.startswith("more"):
        return dl_stat
    if data.startswith("cancel_upload"):
        return upload_button_callback
    if data.startswith(("cancel_turn", "cancel_dl")):
        return cancel_turn_callback
    if data == "ihelp":
        return ihelp_callback
    if data == "icommands" or data.startswith("icmd_"):
        return icommands_callback
    if data == "beck":
        return beck_callback
    if data.startswith("status") or data.startswith("qpage_"):
        return turn_page_callback
    if data.startswith("preview"):
        return preview_actions_callback
    if data.startswith("crfa_"):
        return crftest_apply_callback
    if data == "crfd":
        return crftest_dismiss_callback
    if data.startswith("crfe_"):
        return estimator_callback
    if data.startswith("trk_"):
        return tracks_picker_callback
    if data.startswith("dsk_"):
        return disk_tools_callback
    if data.startswith("rjob_"):
        return retry_job_callback
    if data.startswith("fail_"):
        return failed_jobs_callback
    if data.startswith("pre_"):
        return preset_tools_callback
    if data.startswith("stl_"):
        return stall_watchdog_callback
    if data.startswith("cfmy_"):
        return confirm_yes_callback
    if data.startswith("cfmn_"):
        return confirm_no_callback
    if data.startswith(("flex_ab_", "flex_q_")):
        return flex_tools_callback
    if data.startswith("cfg_"):
        return settings_panel_callback
    if data.startswith("qm_"):
        return queue_manage_callback
    if data.startswith("hst_"):
        return history_stats_callback
    if data.startswith(("ar_apply_", "ar_cancel_")):
        return autorule_proposal_callback
    if data.startswith("qv_"):
        return queue_view_callback
    if data.startswith("qf_"):
        return qfilter_actions_callback
    if data.startswith("dupf_"):
        return dup_force_enqueue_callback
    if data.startswith("ytc_"):
        return yt_collection_callback
    if data.startswith("web_"):
        from bot.web.auth import approval
        return approval
    if data.startswith("hlth_"):
        return health_panel_callback
    if data == "noop":
        return noop_callback
    return None


async def overflow_callback_router(client, query):
    """Resolve cbo_* aliased callbacks in Pyrogram Group 0 before falling through to Group 99."""
    data = normalize_callback_data(getattr(query, "data", b""))
    handler = _resolve_callback_handler(data)
    if handler is not None and handler is not overflow_callback_router:
        return await handler(client, query)
    return None


async def dispatch_telethon_callback(e):
    """
    Compatibility entry point for legacy callback-shaped objects.
    """
    data = normalize_callback_data(getattr(e, "data", b""))
    handler = _resolve_callback_handler(data)
    if handler is not None:
        return await handler(pyro, e)
    return await fallback_callback_handler(pyro, e)


def register_authoritative_callback_handlers(client):
    """
    Registers all inline callback handlers authoritatively on the wzgram/Pyrogram client.
    Group 0: specific business callback patterns.
    Group 99: low-priority fallback diagnostic probe.
    """
    global _handlers_registered
    if _handlers_registered:
        return
    _handlers_registered = True

    try:
        from wzgram.filters import regex
        from wzgram.handlers import CallbackQueryHandler
    except ImportError:
        from pyrogram.filters import regex
        from pyrogram.handlers import CallbackQueryHandler

    # Group 0: Specific handlers
    client.add_handler(CallbackQueryHandler(download_button_callback, filters=regex(r"^cancel_download")), group=0)
    client.add_handler(CallbackQueryHandler(v_info, filters=regex(r"^dl_info")), group=0)
    client.add_handler(CallbackQueryHandler(back, filters=regex(r"^back")), group=0)
    client.add_handler(CallbackQueryHandler(dl_stat, filters=regex(r"^more")), group=0)
    client.add_handler(CallbackQueryHandler(upload_button_callback, filters=regex(r"^cancel_upload")), group=0)
    client.add_handler(CallbackQueryHandler(cancel_turn_callback, filters=regex(r"^(cancel_turn|cancel_dl)")), group=0)
    client.add_handler(CallbackQueryHandler(stats, filters=regex(r"^stats")), group=0)
    client.add_handler(CallbackQueryHandler(pres, filters=regex(r"^pres")), group=0)
    client.add_handler(CallbackQueryHandler(skip_jobs, filters=regex(r"^jskip")), group=0)
    client.add_handler(CallbackQueryHandler(skip, filters=regex(r"^skip")), group=0)
    client.add_handler(CallbackQueryHandler(epause_callback, filters=regex(r"^epause")), group=0)
    client.add_handler(CallbackQueryHandler(eresume_callback, filters=regex(r"^eresume")), group=0)
    client.add_handler(CallbackQueryHandler(ihelp_callback, filters=regex(r"^ihelp$")), group=0)
    client.add_handler(CallbackQueryHandler(icommands_callback, filters=regex(r"^(?:icommands$|icmd_)")), group=0)
    client.add_handler(CallbackQueryHandler(beck_callback, filters=regex(r"^beck$")), group=0)
    client.add_handler(CallbackQueryHandler(turn_page_callback, filters=regex(r"^(?:status|qpage_)")), group=0)
    client.add_handler(CallbackQueryHandler(preview_actions_callback, filters=regex(r"^preview")), group=0)
    client.add_handler(CallbackQueryHandler(crftest_apply_callback, filters=regex(r"^crfa_")), group=0)
    client.add_handler(CallbackQueryHandler(crftest_dismiss_callback, filters=regex(r"^crfd$")), group=0)
    client.add_handler(CallbackQueryHandler(estimator_callback, filters=regex(r"^crfe_")), group=0)
    client.add_handler(CallbackQueryHandler(tracks_picker_callback, filters=regex(r"^trk_")), group=0)
    client.add_handler(CallbackQueryHandler(disk_tools_callback, filters=regex(r"^dsk_")), group=0)
    client.add_handler(CallbackQueryHandler(retry_job_callback, filters=regex(r"^rjob_")), group=0)
    client.add_handler(CallbackQueryHandler(failed_jobs_callback, filters=regex(r"^fail_")), group=0)
    client.add_handler(CallbackQueryHandler(preset_tools_callback, filters=regex(r"^pre_")), group=0)
    client.add_handler(CallbackQueryHandler(stall_watchdog_callback, filters=regex(r"^stl_")), group=0)
    client.add_handler(CallbackQueryHandler(confirm_yes_callback, filters=regex(r"^cfmy_")), group=0)
    client.add_handler(CallbackQueryHandler(confirm_no_callback, filters=regex(r"^cfmn_")), group=0)
    client.add_handler(
        CallbackQueryHandler(flex_tools_callback, filters=regex(r"^flex_(?:ab|q)_")),
        group=0,
    )
    client.add_handler(CallbackQueryHandler(settings_panel_callback, filters=regex(r"^cfg_")), group=0)
    client.add_handler(CallbackQueryHandler(queue_manage_callback, filters=regex(r"^qm_")), group=0)
    client.add_handler(CallbackQueryHandler(history_stats_callback, filters=regex(r"^hst_")), group=0)
    client.add_handler(CallbackQueryHandler(autorule_proposal_callback, filters=regex(r"^ar_(?:apply|cancel)_")), group=0)
    client.add_handler(CallbackQueryHandler(queue_view_callback, filters=regex(r"^qv_")), group=0)
    client.add_handler(CallbackQueryHandler(qfilter_actions_callback, filters=regex(r"^qf_")), group=0)
    client.add_handler(CallbackQueryHandler(dup_force_enqueue_callback, filters=regex(r"^dupf_")), group=0)
    client.add_handler(CallbackQueryHandler(yt_collection_callback, filters=regex(r"^ytc_")), group=0)
    from bot.web.auth import approval
    client.add_handler(CallbackQueryHandler(approval, filters=regex(r"^web_")), group=0)
    client.add_handler(CallbackQueryHandler(health_panel_callback, filters=regex(r"^hlth_")), group=0)
    client.add_handler(CallbackQueryHandler(noop_callback, filters=regex(r"^noop$")), group=0)
    client.add_handler(CallbackQueryHandler(overflow_callback_router, filters=regex(r"^cbo_")), group=0)

    # Group 99: Low-priority fallback probe
    client.add_handler(CallbackQueryHandler(fallback_callback_handler), group=99)


def get_callback_registry():
    client_name = f"{getattr(type(pyro), '__module__', 'pyrogram')}.{getattr(type(pyro), '__name__', 'Client')} (pyro)"
    return {
        "authoritative_client": client_name,
        "callback_handlers": 38,
        "encoder_handlers": [
            "pres",
            "stats0",
            "stats1",
            "stats2",
            "skip",
            "jskip",
            "epause",
            "eresume",
            "stl_",
        ],
        "download_handlers": ["cancel_download", "dl_info", "back", "more 0", "more 1"],
        "upload_handlers": ["cancel_upload"],
        "turn_handlers": ["cancel_turn", "cancel_dl"],
        "navigation_handlers": ["ihelp", "icommands", "icmd_", "beck"],
        "queue_handlers": ["status", "qpage_", "qm_", "qf_", "qv_", "dupf_"],
        "batch_handlers": ["preview"],
        "media_tool_handlers": ["crfa_", "crfd", "crfe_", "trk_", "hst_"],
        "power_handlers": ["dsk_", "fail_", "rjob_", "pre_", "cfg_", "flex_", "hlth_"],
        "confirm_handlers": ["cfmy_", "cfmn_", "ar_apply_", "ar_cancel_"],
        "utility_handlers": ["cbo_", "noop"],
        "fallback_handler": "fallback_callback_handler (group=99)",
    }


def log_callback_registry():
    reg = get_callback_registry()
    LOGS.info(
        f"[CallbackRegistry]\n"
        f"authoritative_client={reg['authoritative_client']}\n"
        f"callback_handlers={reg['callback_handlers']}\n"
        f"encoder_handlers={reg['encoder_handlers']}\n"
        f"download_handlers={reg['download_handlers']}\n"
        f"upload_handlers={reg['upload_handlers']}\n"
        f"turn_handlers={reg['turn_handlers']}"
    )


# Automatically register on the authoritative client on module import
try:
    register_authoritative_callback_handlers(pyro)
except Exception as e:
    LOGS.warning(f"[CallbackRegistry] Deferred authoritative registration: {e}")
