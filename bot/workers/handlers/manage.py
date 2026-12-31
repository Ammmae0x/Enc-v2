from bot.utils.file_io import file_io
import asyncio
import copy
import itertools
import os
import re
import sys
import uuid

def feedparse(*args, **kwargs):
    from bot.utils.rss_utils import feedparse as parse

    return parse(*args, **kwargs)


from bot.utils.preset_utils import persist_override
from bot import (
    config_lock,
    LOGS,
    caption_file,
    dl_pause,
    ffmpeg_file,
    ffmpeg_file2,
    ffmpeg_file3,
    ffmpeg_file4,
    filter_file,
    mux_file,
    parse_file,
    rename_file,
    rss_dict_lock,
    thumb,
)
from bot.config import _bot, conf
from bot.startup.before import entime
from bot.utils.bot_utils import (
    atomic_write_text,
    get_aria2,
    get_bqueue,
    get_html,
    get_pause_status,
    get_queue,
    get_var,
    has_active_pause_lease,
    list_to_str,
    safe_read_text,
    split_text,
    string_escape,
    sync_to_async,
    time_formatter,
)
from bot.utils.bot_utils import encode_job as ejob
from bot.utils.callback_protocol import (
    build_confirm_keyboard,
    create_confirmation_token,
    extract_callback_identity,
    safe_callback_answer,
)
from bot.utils.db_utils import save2db, save2db2, save2db_queue_and_batches
from bot.utils.log_utils import logger
from bot.utils.msg_utils import (
    avoid_flood,
    bc_msg,
    edit_message,
    enquoter,
    event_handler,
    extract_chat_id,
    extract_message_id,
    get_args,
    msg_sleep_delete,
    reply_message,
    try_delete,
    user_is_allowed,
    user_is_owner,
)
from bot.utils.os_utils import (
    file_exists,
    kill_process,
    qclean,
    re_x,
    s_remove,
    updater,
)
from bot.utils.preset_utils import (
    activate_preset,
    build_presets_view,
    delete_preset,
    get_preset,
    save_preset,
)
from bot.utils.rss_utils import schedule_rss, scheduler
from bot.utils.tg_gate import tg_gate
from bot.utils.ui_utils import build_copy_buttons, expandable_quote, html_escape
from bot.workers.downloaders.dl_helpers import get_qbclient

from .manage_lifecycle import (
    _execute_clean_all,
    _execute_clean_queue,
    _execute_nuke_action,
    _persist_runtime_setting,
    _strip_confirm_force_flag,
    allowgroupenc,
    clean,
    clean_all_aria2,
    clean_all_qb,
    fc_forward,
    nuke,
    pause,
    pauseafter,  # noqa: F401
    restart,
    update2,
)
from .manage_diag import (
    change,
    check,
    custom_rename,
    get_mux_args,
    preset_callback,
    preset_cmd,
    reffmpeg,
    reffmpeg2,
    set_mux_args,
    spoiler_cmd,
    testcmd_cmd,
    version2,
    watermark_cmd,
)
from .manage_rss import (
    del_rss,
    rss_editor,
    rss_get,
    rss_handler,
    rss_list,
    rss_sub,
)


async def discap(event, args, client):
    """
    Disable/enable a parsing mechanism or pipeline toggle:
    Required arguments:
        - anilist
            • on/enable (turns on anilist parsing)
            • off/disable (turns off anilist parsing)
            • ___ (no additional argument) (checks state.)
        - caption (Treats file caption as actual filename)
          *won't work if newlines are detected in caption
            • on/enable (to turn on)
            • off/disable (turn off)
            • ___ (to check state.)
        - smart_remux (Remuxes stream directly if input matches target codec with no video filters)
            • on/enable, off/disable, or omit to check state.
        - hw_fallback (Auto-retries in software encoder if HW encoder fails at frame 0)
            • on/enable, off/disable, or omit to check state.
        - bloat_guard (Rejects & skips upload when encoded size >= MAX_OUTPUT_RATIO * input size)
            • on/enable, off/disable, or omit to check state.
    """
    if not user_is_owner(event.sender_id):
        return await try_delete(event)

    no = len(args.split(maxsplit=1))
    if no == 1:
        low_arg = args.casefold()
        if low_arg == "caption":
            if await file_io(file_exists, caption_file):
                reply = "Parse by caption is disabled."
            else:
                reply = "Parse by caption is enabled."
        elif low_arg == "anilist":
            if await file_io(file_exists, parse_file):
                reply = "__Anilist disabled.__"
            else:
                reply = "__Anilist enabled.__"
        elif low_arg in ("smart_remux", "remux"):
            cur = getattr(_bot, "smart_remux", conf.SMART_REMUX_IF_MATCH)
            reply = f"Smart Remux if codec matches is `{'ON' if cur else 'OFF'}`."
        elif low_arg in ("hw_fallback", "fallback"):
            cur = getattr(_bot, "hw_sw_fallback", conf.HW_SW_FALLBACK)
            reply = f"HW-to-SW encoder auto-fallback is `{'ON' if cur else 'OFF'}`."
        elif low_arg in ("bloat_guard", "bloat"):
            cur = getattr(_bot, "bloat_guard", getattr(conf, "BLOAT_GUARD", False))
            ratio = float(getattr(_bot, "max_output_ratio", getattr(conf, "MAX_OUTPUT_RATIO", 0.98)) or 0.98)
            reply = f"Size-Bloat Guard is `{'ON' if cur else 'OFF'}` (ratio threshold `{ratio:.2f}x`)."
        else:
            reply = f"**Unknown argument:** `{args}`"
        return await event.reply(reply)

    from bot.workers.handlers.settings import persist_setting

    arg1, arg2 = args.split(maxsplit=1)
    if arg1.casefold() in ("bloat_guard", "bloat"):
        if arg2.casefold() in ("on", "enable", "true"):
            await persist_setting("bloat_guard", True)
            ratio = float(getattr(_bot, "max_output_ratio", getattr(conf, "MAX_OUTPUT_RATIO", 0.98)) or 0.98)
            reply = f"**Successfully enabled Size-Bloat Guard** (ratio threshold `{ratio:.2f}x`)."
        elif arg2.casefold() in ("off", "disable", "false"):
            await persist_setting("bloat_guard", False)
            reply = "**Successfully disabled Size-Bloat Guard.**"
        else:
            reply = f"Invalid argument for `{arg1}`: `{arg2}`"
        return await msg_sleep_delete(event, reply, time=20, del_rep=True)
    if arg1.casefold() in ("smart_remux", "remux"):
        if arg2.casefold() in ("on", "enable", "true"):
            await persist_setting("smart_remux", True)
            reply = "**Successfully enabled Smart Remux (opt-in when codec matches).**"
        elif arg2.casefold() in ("off", "disable", "false"):
            await persist_setting("smart_remux", False)
            reply = "**Successfully disabled Smart Remux.**"
        else:
            reply = f"Invalid argument for `{arg1}`: `{arg2}`"
        return await msg_sleep_delete(event, reply, time=20, del_rep=True)

    if arg1.casefold() in ("hw_fallback", "fallback"):
        if arg2.casefold() in ("on", "enable", "true"):
            await persist_setting("hw_sw_fallback", True)
            reply = "**Successfully enabled HW-to-SW encoder auto-fallback.**"
        elif arg2.casefold() in ("off", "disable", "false"):
            await persist_setting("hw_sw_fallback", False)
            reply = "**Successfully disabled HW-to-SW encoder auto-fallback.**"
        else:
            reply = f"Invalid argument for `{arg1}`: `{arg2}`"
        return await msg_sleep_delete(event, reply, time=20, del_rep=True)

    if arg1.casefold() == "caption":
        if arg2.casefold() in ("on", "enable"):
            if await file_io(file_exists, caption_file):
                reply = "**Successfully enabled parsing caption as filename**"
            else:
                reply = "__Parsing captions as filename is already enabled__"
            await persist_setting("use_caption", True)
        elif arg2.casefold() in ("off", "disable"):
            if await file_io(file_exists, caption_file):
                reply = "__Parsing captions as filename is already disabled__"
            else:
                reply = "**Successfully disabled parse by caption**"
            await persist_setting("use_caption", False)
        else:
            reply = f"Invalid argument for `{arg1}`: `{arg2}`"
        await msg_sleep_delete(event, reply, time=20, del_rep=True)

    elif arg1.casefold() == "anilist":
        if arg2.casefold() in ("on", "enable"):
            if await file_io(file_exists, parse_file):
                reply = "**Successfully enabled anilist parsing & auto-thumbnail**"
            else:
                reply = "__Anilist has already been enabled__"
            await persist_setting("use_anilist", True)
        elif arg2.casefold() in ("off", "disable"):
            if await file_io(file_exists, parse_file):
                reply = "__Anilist is already disabled__"
            else:
                reply = "**Successfully disabled anilist parsing & auto-thumbnail**"
            await persist_setting("use_anilist", False)
        else:
            reply = f"Invalid argument for `{arg1}`: `{arg2}`"
        await msg_sleep_delete(event, reply, time=20, del_rep=True)

    else:
        await event.reply(
            f"Pray tell thee what does `{args}` mean?\nKindly do /command? -h for how to use this command."
        )


async def auto_rename(event, args, client):
    """
    Ahh yes, the Name filter.
    A tricky command to used indeed
    All arguments are to be separated by '|'

    Required arguments:
        - {anime_name} [Required] (get by clicking i button while downloadingl
        - {replace_name} [Required] (if anime_name is matched use this instead)
        - {replace_caption} [Optional]
            • if not specified caption inherits replace_name.
            • if '0', a digit, is passed, filter is ignored for caption.
            • if '1', a digit, is passed, it is the same as not specifying.
            • if anything else is specified it uses that as caption name instead.
        - {replace_banner} [Optional]
            • if not specified, do nothing.
            • if '0', a digit, is passed, disables anilist for banner & thumbnail and banner inherits the result of {replace_caption}
            • if '1', a digit, is passed, value resulting from {replace_caption} is parsed by anilist for banner and thumbnail
            • if any other value is passed it is parsed by anilist for banner and thumbnail
        {replace_name}, {replace_caption} and {replace_banner} also accept '00', a double digit
        which essentially disables all fiter and anilist parsing for the anime_name.
        {replace_banner} cannot be set without {replace_caption} since it depends on it

    How to use:
        Example : /name My Little Puppy|MLP|0
            - All files with My Little Puppy get renamed to MLP.
            - Caption is ignored and normal settings apply.
        For more examples see filters/Auto-rename.txt.
    """
    fail_msg = (
        "failed…\n**Try:**\n/name " "`(Add_name_to_check_for|Add_name_to_replace_with)`"
    )
    if not user_is_owner(event.sender_id):
        return await try_delete(event)
    try:
        if "|" not in args:
            return await event.reply(fail_msg)
        async with config_lock:
            r_file = ""
            if await asyncio.to_thread(file_exists, rename_file):
                r_file = (await asyncio.to_thread(safe_read_text, rename_file, "", strip=True) or "").rstrip("\n")
            rslt = args.split("|", 1)
            existing_lines = [ln for ln in r_file.split("\n") if ln.strip()] if r_file else []
            for __check in existing_lines:
                if __check.split("|")[0].casefold() == rslt[0].casefold():
                    return await event.reply(
                        "__Already added.__\n" "To edit, remove and add again."
                    )
            new_content = (r_file + "\n" + str(args)) if r_file else str(args)
            n_no = len(existing_lines)
            r_file = new_content.strip()
            if not await persist_override(rename_file, r_file, "autoname", save2db2):
                return await event.reply("Failed to persist configuration.")
        await event.reply(
            f"**NO:** `{n_no}`\n\n"
            f"**Check for: **`{rslt[0]}`\n"
            f"**Replace with: ** `{rslt[1]}`"
        )
    except Exception as _exc:
        await event.reply("Error Occurred")
        await logger(_exc)


async def v_auto_rename(event, args, client):
    """View all name filters."""
    if not user_is_owner(event.sender_id):
        return await try_delete(event)
    if not await file_io(file_exists, rename_file):
        return await reply_message(event, "<b>🏷 Name Filters:</b> <i>Nothing configured yet.</i>", quote=True, parse_mode="html")
    r_file = (await file_io(safe_read_text, rename_file, "") or "").rstrip()
    if not r_file:
        return await reply_message(event, "<b>🏷 Name Filters:</b> <i>Nothing configured yet.</i>", quote=True, parse_mode="html")
    lines = [f"{idx}. {line}" for idx, line in enumerate(r_file.split("\n")) if line.strip()]
    joined = "\n".join(lines)
    if len(joined) <= 3200:
        header = f"<b>🏷 Auto-Rename Filters</b> (<code>{len(lines)}</code> rules)\n"
        body = expandable_quote(joined) if len(lines) > 6 else f"<pre><code>{html_escape(joined)}</code></pre>"
        return await reply_message(event, header + body, quote=True, parse_mode="html")

    replies = await split_text(joined)
    for i, chunk in zip(itertools.count(1), replies):
        await reply_message(
            event,
            f"<b>🏷 Auto-Rename Filters #{i}</b>\n<pre><code>{html_escape(chunk)}</code></pre>",
            quote=True,
            parse_mode="html",
        )


async def del_auto_rename(event, args, client):
    """
    Unlike it's adding counterpart, removing is quite easy simply;
    Do /vname and copy the exact filter you want to remove or its number:
    Then as argument, pass:
        - one of the filter listed out
            (might fail if there are whitelines)
        - the number stated next to it

    *command requires the above argument
    """
    fail_msg = (
        "failed\n**Try:**\n/delname "
        "`(Add_name_to_check_for|Add_name_to_replace_with)`"
    )
    if not user_is_owner(event.sender_id):
        return await try_delete(event)
    try:
        if "|" not in args:
            if not args.isdigit():
                return await event.reply(fail_msg)
        async with config_lock:
            if not await asyncio.to_thread(file_exists, rename_file):
                return await event.reply("__No name filters found.__")
            r_file = await asyncio.to_thread(safe_read_text, rename_file, "", strip=True) or ""
            if not r_file:
                return await event.reply("__No name filters found.__")
            if args.isdigit():
                dat = r_file.split("\n")
                if ((args := int(args)) + 1) > len(dat):
                    return await event.reply(
                        "__Not found check /vname and pass appropriate number__"
                    )
                rslt = dat[args].split("|", 1)
                dat.pop(args)
                r_file = list_to_str(dat, "\n")
            else:
                dat = r_file.split("\n")
                if args not in dat:
                    return await event.reply("__Not found check with__ /vname")
                dat.remove(args)
                r_file = list_to_str(dat, "\n")
                rslt = args.split("|", 1)

            if not await persist_override(rename_file, r_file, "autoname", save2db2):
                return await event.reply("Failed to persist configuration.")
        lhs = rslt[0] if len(rslt) >= 1 else ""
        rhs = rslt[1] if len(rslt) >= 2 else ""
        return await event.reply(
            f"**Will no longer check for: **`{lhs}`\n"
            f"**and replace with: ** `{rhs}`"
        )
    except Exception as _exc:
        await logger(_exc)


async def filter(event, args, client):
    """
    Another filter command. (Not to be confused with namefilter)
    Unlike namefilter this targets the file_name and is universal.
    Requires the Following arguments:
        -f  *(raw filter} [High priority]
        -rm {what to remove} removes the specified string from all filenames
            can be used with multiple items each separated/delimited with '|'
        -tf {filetag}
            • … <str> (force tag all file as your input without the '[]')
            • disable <str> (to disable)
            • auto <str> (tag files as usual) (default behaviour if argument is not specified)
        -tc {captag}
            • … <str> (tag all captions as …)
            • disable <str> (to disable)
            • auto <str> (tag captions as usual) (default if not specified.)
            • to add more info add '{auto}' to argument.
              that way both the original caption tag
              and the added one is displayed.
        if arguments contains spaces put them in quotes
        else they'll be missing

    Note: Each usage of this command will overwrite the previous even if the argument wasn't specified
    so always specify the argument you want to use each time you send the command.
    *raw format:- 'what_to_remove\\ntag_file_as\\ntag_caption_as'
    *must specify an argument.

    Related commands:
        - /vfilter, /delfilter
    """
    if not user_is_owner(event.sender_id):
        return await try_delete(event)
    try:
        arg = get_args("-f", "-rm", "-tc", "-tf", to_parse=args)
        if not arg.f and not arg.rm and not arg.tc and not arg.tf:
            return await event.reply(f"`{filter.__doc__}`")

        f = arg.rm or "__disabled."
        t = arg.tf or "auto"
        c = arg.tc or "auto"
        temp = string_escape(arg.f) or f"{f}\n{t}\n{c}"
        async with config_lock:
            if not await persist_override(filter_file, temp, "filter", save2db2):
                return await event.reply("Failed to persist configuration.")
        await event.reply("**Changed filters Successfully!**.")
        await asyncio.sleep(2)
        await vfilter(event, args, client)
    except Exception as _exc:
        await event.reply("Error Occurred")
        await logger(_exc)


async def vfilter(event, args, client):
    """View currently added filter."""
    if not user_is_owner(event.sender_id):
        return await try_delete(event)
    try:
        if not await file_io(file_exists, filter_file):
            return await event.reply("`❌ No Filters Found!`")
        raw_fil = await file_io(safe_read_text, filter_file, None)
        if raw_fil is None:
            return await event.reply("`❌ No Filters Found!`")
        fil = raw_fil.strip("\n").split("\n")
        fil1, fil2, fil3 = (fil + ["N/A", "N/A", "N/A"])[:3]
        await reply_message(
            event,
            "<b>🧩 Active Global Filter</b>\n\n"
            f"<b>• Remove:</b> <code>{html_escape(fil1)}</code>\n"
            f"<b>• Tag File as:</b> <code>{html_escape(fil2)}</code>\n"
            f"<b>• Tag Caption as:</b> <code>{html_escape(fil3)}</code>",
            quote=True,
            parse_mode="html",
        )
    except Exception as _exc:
        await event.reply("An Error Occurred.")
        await logger(_exc)


async def rmfilter(event, args, client):
    """Delete previously added filter"""
    if not user_is_owner(event.sender_id):
        return await try_delete(event)
    try:
        async with config_lock:
            if not await asyncio.to_thread(file_exists, filter_file):
                await event.reply("❌ No Filters Found To Delete")
                return
            if not await persist_override(filter_file, None, "filter", save2db2):
                return await event.reply("Failed to persist configuration.")
        await event.reply("`Filters Deleted!`")
    except Exception as _exc:
        await logger(_exc)
        try:
            await event.reply("Error Occurred")
        except Exception:
            pass


async def _atomic_download_replace(download_fn, dest_path: str, *, validate=None) -> str | None:
    """Download media into a sibling temp file, verify non-empty, and atomically replace `dest_path`."""
    parent = os.path.dirname(os.path.abspath(dest_path)) or "."
    await file_io(os.makedirs, parent, exist_ok=True)
    tmp_path = os.path.join(parent, f".{os.path.basename(dest_path)}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        res = await download_fn(tmp_path)
        actual = str(res) if isinstance(res, str) and await file_io(os.path.isfile, res) else tmp_path
        if not await file_io(os.path.isfile, actual) or await file_io(os.path.getsize, actual) <= 0:
            return None
        if validate is not None and not await file_io(validate, actual):
            return None
        if os.path.abspath(actual) != os.path.abspath(dest_path):
            await file_io(os.replace, actual, dest_path)
        return dest_path
    finally:
        if await file_io(os.path.exists, tmp_path):
            try:
                await file_io(os.remove, tmp_path)
            except OSError:
                pass


async def save_thumb(event, args, client):
    """Save/replace default thumbnail"""
    if not user_is_owner(event.sender_id):
        return
    if not event.photo:
        return
    raw_caption = getattr(event, "raw_text", None)
    if not isinstance(raw_caption, str):
        raw_caption = getattr(event, "text", None)
    if isinstance(raw_caption, str) and raw_caption.lstrip().startswith(("/", "!")):
        return
    if not event.is_private and not get_var("groupenc"):
        rply = (
            "`Ignoring…`\nTurn on encoding videos in groups with "
            "`/groupenc on` to enable setting thumbnails in groups.\n"
            "__This message shall self-destruct in 20 seconds.__"
        )
        return await msg_sleep_delete(event, rply, time=20)
    saved_path = await _atomic_download_replace(
        lambda p: event.client.download_media(event.media, file=p),
        thumb,
    )
    if not saved_path:
        return await event.reply("**Failed to download thumbnail.**")
    try:
        import bot.utils.db_utils as _db_utils

        save_thumb_fn = getattr(_db_utils, "save_thumb_store", None)
        if callable(save_thumb_fn):
            th_mirrors: list = []
            await asyncio.to_thread(
                _db_utils.buffered_config_write, th_mirrors, save_thumb_fn, thumb
            )
            for m_data, m_db in th_mirrors:
                _db_utils.schedule_mongo_mirror(m_data, m_db)
    except Exception as _th_exc:
        LOGS.debug(f"[thumb] Mongo mirror skipped: {_th_exc}")
    await event.reply("**Thumbnail Saved Successfully.**")


async def del_thumb(event, args, client):
    """Delete custom default thumbnail and persist deletion across restarts."""
    if not user_is_owner(event.sender_id):
        return await try_delete(event)
    had_thumb = bool(thumb and await file_io(file_exists, thumb))
    await file_io(s_remove, thumb)
    persisted = False
    try:
        import bot.utils.db_utils as _db_utils

        del_thumb_fn = getattr(_db_utils, "delete_thumb_store", None)
        if callable(del_thumb_fn):
            th_mirrors: list = []
            res = await asyncio.to_thread(
                _db_utils.buffered_config_write, th_mirrors, del_thumb_fn
            )
            for m_data, m_db in th_mirrors:
                _db_utils.schedule_mongo_mirror(m_data, m_db)
            persisted = res is not False
    except Exception as _th_exc:
        LOGS.debug(f"[thumb] Deletion store sync skipped: {_th_exc}")
    if had_thumb:
        msg = (
            "<b>🗑 Custom thumbnail deleted.</b>\n"
            "<i>Persisted across restarts. Send any photo to set a new thumbnail.</i>"
            if persisted
            else "<b>🗑 Custom thumbnail deleted.</b>\n"
            "<i>Send any photo to set a new thumbnail.</i>"
        )
    else:
        msg = (
            "<b>ℹ️ No custom thumbnail was saved.</b>\n"
            "<i>Cleared any leftover thumbnail state across restarts. Send any photo to set one.</i>"
            if persisted
            else "<b>ℹ️ No custom thumbnail was saved.</b>\n<i>Send any photo to set one.</i>"
        )
    return await reply_message(event, msg, quote=True, parse_mode="html")

__all__ = [
    "LOGS",
    "_atomic_download_replace",
    "_bot",
    "_execute_clean_all",
    "_execute_clean_queue",
    "_execute_nuke_action",
    "_persist_runtime_setting",
    "_strip_confirm_force_flag",
    "activate_preset",
    "allowgroupenc",
    "asyncio",
    "atomic_write_text",
    "auto_rename",
    "avoid_flood",
    "bc_msg",
    "build_confirm_keyboard",
    "build_copy_buttons",
    "build_presets_view",
    "caption_file",
    "change",
    "check",
    "clean",
    "clean_all_aria2",
    "clean_all_qb",
    "conf",
    "copy",
    "create_confirmation_token",
    "custom_rename",
    "del_auto_rename",
    "del_rss",
    "del_thumb",
    "delete_preset",
    "discap",
    "dl_pause",
    "edit_message",
    "ejob",
    "enquoter",
    "entime",
    "event_handler",
    "expandable_quote",
    "extract_callback_identity",
    "extract_chat_id",
    "extract_message_id",
    "fc_forward",
    "feedparse",
    "ffmpeg_file",
    "ffmpeg_file2",
    "ffmpeg_file3",
    "ffmpeg_file4",
    "file_exists",
    "filter",
    "filter_file",
    "get_args",
    "get_aria2",
    "get_bqueue",
    "get_html",
    "get_mux_args",
    "get_pause_status",
    "get_preset",
    "get_qbclient",
    "get_queue",
    "get_var",
    "has_active_pause_lease",
    "html_escape",
    "itertools",
    "kill_process",
    "list_to_str",
    "logger",
    "msg_sleep_delete",
    "mux_file",
    "nuke",
    "os",
    "parse_file",
    "pause",
    "preset_callback",
    "preset_cmd",
    "qclean",
    "re",
    "re_x",
    "reffmpeg",
    "reffmpeg2",
    "rename_file",
    "reply_message",
    "restart",
    "rmfilter",
    "rss_dict_lock",
    "rss_editor",
    "rss_get",
    "rss_handler",
    "rss_list",
    "rss_sub",
    "s_remove",
    "safe_callback_answer",
    "safe_read_text",
    "save2db",
    "save2db2",
    "save2db_queue_and_batches",
    "save_preset",
    "save_thumb",
    "schedule_rss",
    "scheduler",
    "set_mux_args",
    "split_text",
    "spoiler_cmd",
    "string_escape",
    "sync_to_async",
    "sys",
    "testcmd_cmd",
    "tg_gate",
    "thumb",
    "time_formatter",
    "try_delete",
    "update2",
    "updater",
    "user_is_allowed",
    "user_is_owner",
    "uuid",
    "v_auto_rename",
    "version2",
    "vfilter",
    "watermark_cmd",
]
