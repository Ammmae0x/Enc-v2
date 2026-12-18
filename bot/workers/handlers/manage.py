import asyncio
import copy
import itertools
import os
import re
import sys
import uuid

from feedparser import parse as feedparse

from bot import (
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
from bot.utils.db_utils import save2db, save2db2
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


def _strip_confirm_force_flag(args: str | None) -> tuple[bool, str]:
    """Return `(force_confirmed, remaining_args)` stripping `-y` / `--force` tokens."""
    tokens = str(args or "").split()
    force = False
    kept = []
    for tok in tokens:
        if tok.lower() in ("-y", "--yes", "--force"):
            force = True
        else:
            kept.append(tok)
    return force, " ".join(kept).strip()


async def _execute_nuke_action(reply_fn) -> None:
    if not _bot.docker_deployed:
        await reply_fn("<b>☢️ Nuked:</b> <code>Exited.</code>")
    else:
        rst = await reply_fn("<b>☢️ Trying To Nuke…</b>")
        await asyncio.sleep(1)
        if rst is not None:
            await edit_message(
                rst,
                "<b>☢️ Nuked!</b>",
                buttons=[],
                force=True,
                min_interval=0.0,
                parse_mode="html",
            )

    try:
        await clean_all_qb()
    except Exception as exc:
        LOGS.debug(f"[nuke] qBittorrent cleanup skipped: {exc}")

    try:
        from bot.startup.after import on_termination

        await on_termination(exit_process=False)
    except Exception as exc:
        LOGS.warning(f"[nuke] Graceful termination flush warning: {exc}")

    try:
        from bot.utils.os_utils import clean_inactive_workspace_dirs

        clean_inactive_workspace_dirs()
    except Exception as exc:
        LOGS.warning(f"[nuke] Workspace cleanup warning: {exc}")

    sys.exit(0)


async def nuke(event, args, client):
    """Stop/Nuke bot. Requires inline confirmation unless `-y` or `--force` is passed."""
    if not user_is_owner(event.sender_id):
        return await msg_sleep_delete(event, "😂", time=5, del_rep=True)
    try:
        force, _ = _strip_confirm_force_flag(args)
        if not force:
            async def _on_nuke(query, _entry):
                await _execute_nuke_action(
                    lambda txt: edit_message(query, txt, buttons=[], force=True, min_interval=0.0, parse_mode="html")
                )

            token = create_confirmation_token(
                "nuke",
                event.sender_id,
                extract_chat_id(event),
                on_confirm=_on_nuke,
            )
            prompt = (
                "<b>⚠️ Confirm Bot Nuke</b>\n"
                "This will purge qBittorrent tasks, wipe workspace files, and shut down the bot.\n\n"
                "<i>Tip: Pass <code>/nuke -y</code> to skip confirmation. Expires in 60s.</i>"
            )
            return await reply_message(
                event,
                prompt,
                quote=True,
                buttons=build_confirm_keyboard(token, "☢️ Yes, Nuke Bot"),
                parse_mode="html",
            )

        await _execute_nuke_action(
            lambda txt: reply_message(event, txt, quote=True, parse_mode="html")
        )
    except Exception as _exc:
        await event.reply("Error Occurred")
        await logger(_exc)


async def restart(event, args, client):
    """Restart the bot after draining active resources."""
    if not user_is_owner(event.sender_id):
        return await try_delete(event)
    try:
        rst = await event.reply("`Trying To Restart`")
        await asyncio.sleep(1)
        rst_msg = "Restarting Please Wait…"
        edited_rst = await edit_message(rst, f"`{rst_msg}`")
        if edited_rst:
            rst = edited_rst
        rst_cid = extract_chat_id(rst, fallback=getattr(event, "chat_id", None))
        rst_mid = extract_message_id(rst)
        message = f"{rst_cid}:{rst_mid}" if (rst_cid and rst_mid) else str(rst)
        await enquoter(rst_msg, rst)
        try:
            await asyncio.wait_for(clean_all_qb(), timeout=2.0)
        except Exception:
            pass
        await re_x("restart", message)
    except Exception as _exc:
        await event.reply("Error Occurred")
        await logger(_exc)


async def update2(client, message):
    """Fetches latest update for bot"""
    try:
        sender_id = getattr(getattr(message, "from_user", None), "id", None) or getattr(
            message, "sender_id", None
        )
        if not user_is_owner(sender_id):
            return await try_delete(message)
        upt_mess = "Updating…"
        reply = await message.reply(f"`{upt_mess}`")
        await enquoter(upt_mess, reply)
        try:
            await asyncio.wait_for(clean_all_qb(), timeout=2.0)
        except Exception:
            pass
        await updater(reply)
    except Exception as _exc:
        await logger(_exc)
        try:
            await reply_message(message, f"`❌ Update failed: {str(_exc).replace('`', '')[:300]}`", quote=True)
        except Exception:
            pass


async def clean_all_aria2():
    aria2 = await sync_to_async(get_aria2)
    if aria2:
        downloads = await sync_to_async(aria2.get_downloads)
        await asyncio.sleep(3)
        await sync_to_async(
            aria2.remove, downloads, force=True, files=True, clean=True
        )


async def clean_all_qb():
    qb = await sync_to_async(get_qbclient)
    for torrent in await sync_to_async(qb.torrents_info):
        print(f"{torrent.hash[-6:]}: {torrent.name} ({torrent.state})")
        await sync_to_async(
            qb.torrents_delete, delete_files=True, torrent_hashes=torrent.hash
        )


def _persist_runtime_setting(key: str, value) -> None:
    """Persist a runtime setting when `key` is allowlisted."""
    try:
        from bot.workers.handlers.settings import (
            ALLOWLISTED_SETTING_KEYS,
            update_runtime_setting,
        )

        if key in ALLOWLISTED_SETTING_KEYS:
            update_runtime_setting(key, value)
    except Exception as exc:
        LOGS.debug(f"[manage] Settings persistence skipped for {key}: {exc}")


async def _execute_clean_queue() -> str:
    from bot import queue_lock
    from bot.utils.bot_utils import encode_info as einfo
    from bot.utils.queue_query import clear_queue_undo_snapshot
    from bot.utils.queue_utils import bump_queue_version
    from bot.workers.auto import transcode
    from bot.workers.auto.pipeline import upload_pipeline
    from bot.workers.downloaders.dl_helpers import cancel_prefetch
    from bot.workers.handlers.queue import sync_active_queue_uids

    clear_queue_undo_snapshot()
    async with queue_lock:
        queue = get_queue()
        protected_qids: set = set(upload_pipeline.in_flight_qids or ())
        active_id = getattr(einfo, "queue_id", None)
        if active_id is not None and active_id in queue:
            protected_qids.add(active_id)

        if not protected_qids:
            cancel_prefetch(force=True)
        else:
            for qid in list(queue.keys()):
                if qid not in protected_qids:
                    cancel_prefetch(target_qid=qid)

        removed_keys = [k for k in list(queue.keys()) if k not in protected_qids]
        count = len(removed_keys)
        for k in removed_keys:
            queue.pop(k, None)

        bqueue = get_bqueue()
        if not protected_qids:
            bqueue.clear()
        else:
            for bk in [k for k in list(bqueue.keys()) if k not in protected_qids]:
                bqueue.pop(bk, None)

        for mk in [k for k in list(_bot.queue_meta.keys()) if k not in protected_qids]:
            _bot.queue_meta.pop(mk, None)

        protected_override_keys = set(protected_qids)
        for pk in protected_qids:
            if isinstance(pk, tuple) and len(pk) == 2:
                protected_override_keys.add(f"{pk[0]}:{pk[1]}")
                protected_override_keys.add(str(pk))

        for ok in [k for k in list(_bot.job_map_overrides.keys()) if k not in protected_override_keys]:
            _bot.job_map_overrides.pop(ok, None)
        for ak in [k for k in list(transcode._job_attempts.keys()) if k not in protected_override_keys]:
            transcode._job_attempts.pop(ak, None)

        sync_active_queue_uids()
        bump_queue_version()

    await save2db()
    await save2db("batches")
    if protected_qids:
        return (
            f"<b>🧹 Cleared pending queued items</b> (<code>{count}</code> removed, "
            f"<code>{len(protected_qids)}</code> active/in-flight preserved)."
        )
    return f"<b>🧹 Cleared ALL queued items</b> (<code>{count}</code> removed)."


async def _execute_clean_all() -> str:
    from bot import queue_lock
    from bot.utils.queue_query import clear_queue_undo_snapshot
    from bot.utils.queue_utils import bump_queue_version
    from bot.workers.auto import transcode
    from bot.workers.auto.pipeline import upload_pipeline
    from bot.workers.downloaders.dl_helpers import cancel_prefetch
    from bot.workers.handlers.queue import sync_active_queue_uids

    await upload_pipeline.cancel_all(timeout=1.0)
    cancel_prefetch(force=True)
    clear_queue_undo_snapshot()
    async with queue_lock:
        q_count = len(get_queue())
        get_bqueue().clear()
        get_queue().clear()
        _bot.queue_meta.clear()
        _bot.job_map_overrides.clear()
        transcode._job_attempts.clear()
        sync_active_queue_uids()
        bump_queue_version()
    await save2db()
    await save2db("batches")
    await qclean()
    await clean_all_aria2()
    try:
        await clean_all_qb()
    except Exception:
        pass
    return f"<b>🧹 Workspace Cleaned</b>\nCleared <code>{q_count}</code> queued job(s), stopped active processes, and wiped temporary/cached downloads."


async def clean(event, args, client):
    """
    Cleans:
        all files in known working directories
        queued items
        encoding processes
        cached files - if caching is enabled

    Or:
    if 'aria2' is specified;
        cleans only files downloaded by aria2
            Not advised if you're currently encoding.
    if 'ffmpeg' is specified;
        kills all ffmpeg processes
            Not advised if you're running multiple ffmpeg process.
    if 'queue' is specified;
        clears all queued items.
            Not advised if encoding as already started, use /clear all instead
    Pass `-y` or `--force` to skip inline confirmation.
    """
    if not user_is_owner(event.sender_id):
        return await try_delete(event)
    try:
        force, cleaned_arg = _strip_confirm_force_flag(args)
        low_arg = cleaned_arg.casefold()
        if low_arg == "ffmpeg":
            kill_process("ffmpeg")
            return await reply_message(event, "<b>🛑 Killed all <code>ffmpeg</code> processes.</b>", quote=True, parse_mode="html")
        if low_arg == "queue":
            if not force:
                q_count = len(get_queue())
                async def _on_clean_q(query, _entry):
                    msg = await _execute_clean_queue()
                    await edit_message(query, msg, buttons=[], force=True, min_interval=0.0, parse_mode="html")

                token = create_confirmation_token("clean_queue", event.sender_id, extract_chat_id(event), on_confirm=_on_clean_q)
                return await reply_message(
                    event,
                    f"<b>⚠️ Confirm Queue Wipe</b>\nThis will clear all <code>{q_count}</code> queued job(s) &amp; batches.\n\n<i>Pass <code>/clean queue -y</code> to skip confirmation. Expires in 60s.</i>",
                    quote=True,
                    buttons=build_confirm_keyboard(token, "🧹 Clear All Queue"),
                    parse_mode="html",
                )
            msg = await _execute_clean_queue()
            return await reply_message(event, msg, quote=True, parse_mode="html")

        if low_arg in ("aria", "aria2"):
            await clean_all_aria2()
            return await reply_message(event, "<b>🧹 Cleaned up all aria2 files.</b>", quote=True, parse_mode="html")
        if low_arg in ("qbit", "qbittorrent", "qb"):
            await clean_all_qb()
            return await reply_message(event, "<b>🧹 Cleaned up all qBittorrent files.</b>", quote=True, parse_mode="html")

        if not force:
            q_count = len(get_queue())
            async def _on_clean_all(query, _entry):
                await edit_message(query, "<b>🧹 Cleaning workspace &amp; stopping encodes…</b>", buttons=[], force=True, min_interval=0.0, parse_mode="html")
                msg = await _execute_clean_all()
                await edit_message(query, msg, buttons=[], force=True, min_interval=0.0, parse_mode="html")

            token = create_confirmation_token("clean_all", event.sender_id, extract_chat_id(event), on_confirm=_on_clean_all)
            return await reply_message(
                event,
                f"<b>⚠️ Confirm Full Clean</b>\nStops active encodes, clears <code>{q_count}</code> queued job(s), and wipes downloads/encode/aria2/qBit files.\n\n<i>Pass <code>/clean -y</code> to skip confirmation. Expires in 60s.</i>",
                quote=True,
                buttons=build_confirm_keyboard(token, "🧹 Yes, Clean All"),
                parse_mode="html",
            )

        msg = await _execute_clean_all()
        await reply_message(event, msg, quote=True, parse_mode="html")
        return
    except Exception as e:
        await logger(e)
        await reply_message(event, f"<b>🚨 Clean Error:</b> <pre><code>{html_escape(str(e))}</code></pre>", quote=True, parse_mode="html")


async def allowgroupenc(event, args, client):
    """
    Turns on group encoding on and off;
    Group encoding allows bot to:
        - Download & encode files in group (doesn't affect the /leech command)
        - Set thumbnails in group.

    Required arguments:
        - off/disable (disable group encode)
        - on/enable (enable group encode)
        <All arguments are not case sensitive.>
    """
    if not user_is_owner(event.sender_id):
        return await event.delete()
    groupenc = get_var("groupenc")

    if not args:
        if groupenc:
            return await event.reply("`Encoding in group is enabled.`")
        else:
            return await event.reply("`Encoding in group is disabled.`")

    if args.casefold() == "off" or args.casefold() == "disable":
        if not groupenc:
            return await event.reply("**Already turned off**")
        groupenc.clear()
        await event.reply("**Turned off Successfully**")
    if args.casefold() == "on" or args.casefold() == "enable":
        if groupenc:
            return await event.reply("**Already turned on**")
        groupenc.append(1)
        await event.reply(
            "**Group Encoding Turned on Successfully**\n__Persists till bot restarts!__"
        )


async def custom_rename(event, args, client):
    """
    Set a custom rename format if args are passed without parameters
    Available variables:
        {season} Season number ('S' not added)
        {episode} Episode number
        {title} Title of video
        {quality} Quality of anime (Already in [])
        {codec} codec of video (Already in [])
        {audio} Audio(s) in video
        *Extension is added automatically
    Or send one of the following params:
        -c To check if a custom rename is set
        -d to delete previously set custom_rename
        -r to reset back to what was set in env

    """
    sender_id = getattr(event, "sender_id", None)
    if sender_id is None and getattr(event, "from_user", None) is not None:
        sender_id = getattr(event.from_user, "id", None)
    if not user_is_owner(sender_id):
        return await try_delete(event)
    arg, args = get_args(
        ["-c", "store_true"],
        ["-d", "store_true"],
        ["-r", "store_true"],
        to_parse=args,
        get_unknown=True,
    )
    if (arg.c or arg.d or arg.r) and args:
        return await event.reply(f"`{custom_rename.__doc__}`")
    state = f"**Custom rename format is {'not ' if not _bot.custom_rename else ''}present.**"
    if arg.c:
        return await event.reply(state)
    if arg.d:
        if not _bot.custom_rename:
            return await event.reply(state)
        _bot.custom_rename = None
        await save2db2(None, "cus_rename")
        return await event.reply("Custom rename format deleted.")
    if arg.r:
        if not conf.CUSTOM_RENAME:
            return await event.reply("Custom rename format not added in env.")
        _bot.custom_rename = conf.CUSTOM_RENAME.strip()
        await save2db2(_bot.custom_rename, "cus_rename")
        return await event.reply("Custom rename format has been reset to value in env.")
    _bot.custom_rename = args
    await save2db2(args, "cus_rename")
    return await event.reply("**Custom rename format has been changed.**")


async def set_mux_args(event, args, client):
    """
    Set, reset or disable muxing after transcoding.
    Arguments:
        ffmpeg params without the (-i input & output)
            Do not pass encoding params, only map, metadata, dispositions are allowed.
        or:

        reset
            to reset the mux_args to same parameter in env.
            - if env is not set it is disabled.
    """
    if not user_is_owner(event.sender_id):
        return await try_delete(event)
    try:
        if args.casefold() == "reset":
            if not conf.MUX_ARGS:
                if file_exists(mux_file):
                    s_remove(mux_file)
                    await save2db2(None, "mux_args")
                    return await event.reply("**Successfully unset mux_args**")
                else:
                    return await event.reply(
                        f"**Muxing argument was not set; Therefore cannot {args}!**"
                    )
            args = conf.MUX_ARGS
        atomic_write_text(mux_file, str(args) + "\n")
        await save2db2(args, "mux_args")
        await reply_message(
            event,
            f"<b>⚙️ Updated <code>mux_args</code></b>\n<pre><code>{html_escape(args)}</code></pre>",
            quote=True,
            buttons=build_copy_buttons("📋 Copy Mux Args", str(args)),
            parse_mode="html",
        )
    except Exception as _exc:
        await logger(_exc)


async def get_mux_args(event, args, client):
    """
    Get currently set mux_args
    Requires no arguments and any given will be ignored.
    """
    if not user_is_owner(event.sender_id):
        return await try_delete(event)
    if not file_exists(mux_file):
        return await avoid_flood(event.reply, "__mux_args not set.__")
    m = (safe_read_text(mux_file, "") or "").rstrip("\n").rstrip()
    if not m:
        return await avoid_flood(event.reply, "__mux_args not set.__")

    await reply_message(
        event,
        f"<b>⚙️ Current <code>mux_args</code></b>\n<pre><code>{html_escape(m)}</code></pre>",
        quote=True,
        buttons=build_copy_buttons("📋 Copy Mux Args", m),
        parse_mode="html",
    )


async def change(event, args, client):
    """
    Changes bot encoding params;

    Requires full shell command with '''{}''' for input and output (use double quotes for better performance)
        - Binary name must me be included in argument and must installed locally or in docker
        - Both ffmpeg and handbrake-cli are tested and supported. (Test if others work)
        - ffmpeg two-pass requires specifying input twice which is currently not supported.
            • As a workaround you can create a custom shell script (.sh)
              check handbrakecli.sh for an example on how to create a custom script then do /set myscript.sh
              for bot to always use your script while encoding.
    Or… path/to/shell_script.sh as arguments.
    To set for FFMPEG2(or 3 or 4), add -2 or -3 and so on, before the shell command for encoding.
    """
    if not user_is_owner(event.sender_id):
        return await try_delete(event)
    try:
        do_check = False
        raw_args = str(args or "").strip()
        if raw_args.startswith("--check "):
            do_check = True
            args = raw_args[len("--check "):].strip()
        elif raw_args.endswith(" --check"):
            do_check = True
            args = raw_args[: -len(" --check")].strip()

        if args.startswith("-2"):
            args = (args.split("-2", maxsplit=1)[1]).strip()
            file = ffmpeg_file2
            db = "ffmpeg2"
            s = "2"
        elif args.startswith("-3"):
            args = (args.split("-3", maxsplit=1)[1]).strip()
            file = ffmpeg_file3
            db = "ffmpeg3"
            s = "3"
        elif args.startswith("-4"):
            args = (args.split("-4", maxsplit=1)[1]).strip()
            file = ffmpeg_file4
            db = "ffmpeg4"
            s = "4"
        else:
            file = ffmpeg_file
            db = "ffmpeg"
            s = ""

        if args.startswith("--check "):
            do_check = True
            args = args[len("--check "):].strip()

        from bot.workers.encoders.encode import sanitize_ffmpeg_template

        args = sanitize_ffmpeg_template(args)

        if do_check:
            from bot.utils.preset_utils import validate_ffmpeg_template

            ok, elapsed_s, detail = await validate_ffmpeg_template(args)
            if not ok:
                return await reply_message(
                    event,
                    f"<b>❌ Dry-Run Validation Failed (<code>{elapsed_s:.2f}s</code>) — Not Saved</b>\n"
                    f"<pre><code>{html_escape(detail)}</code></pre>",
                    quote=True,
                    parse_mode="html",
                )

        atomic_write_text(file, str(args) + "\n")

        await save2db2(args, db)
        ejob.reset() if s else None
        busy_note = (
            "\n<i>(Active multi-pass job keeps its snapshotted config until completion.)</i>"
            if s and ejob.busy
            else ""
        )
        await reply_message(
            event,
            f"<b>⚙️ Updated <code>ffmpeg{html_escape(s)}</code> Parameters</b>\n"
            f"<pre><code>{html_escape(args)}</code></pre>{busy_note}",
            quote=True,
            buttons=build_copy_buttons("📋 Copy Command", str(args)),
            parse_mode="html",
        )
    except Exception as _exc:
        await logger(_exc)


async def check(event, args, client):
    """
    Get custom encoding params.
    Arguments:
        -2
        -3
        -4
        To check for ffmpeg2, 3 and 4 custom encoding params
    No argument to check first encoding params
    """
    if not user_is_owner(event.sender_id):
        return await try_delete(event)
    if not args:
        file = ffmpeg_file
        args = ""
    elif "-2" in (args := args[:2]):
        file = ffmpeg_file2
    elif "-3" in args:
        file = ffmpeg_file3
    elif "-4" in args:
        file = ffmpeg_file4
    else:
        return

    if not file_exists(file):
        return await event.reply(
            "**Encoding params not found, use /set to set encoding params.**"
        )

    ffmpeg = (safe_read_text(file, "") or "").rstrip()
    if not ffmpeg:
        return await event.reply(
            "**Encoding params not found, use /set to set encoding params.**"
        )

    slot = args[1:] if args else ""
    await reply_message(
        event,
        f"<b>⚙️ Active <code>ffmpeg{html_escape(slot)}</code> Parameters</b>\n"
        f"<pre><code>{html_escape(ffmpeg)}</code></pre>",
        quote=True,
        buttons=build_copy_buttons("📋 Copy Command", ffmpeg),
        parse_mode="html",
    )


async def reffmpeg(event, args, client):
    """
    Reset encoding params.
    Default value to reset to, it is either set in .env or contained in .config
    Arguments:
        -2
        -3
        -4
        To reset or unset ffmpeg2,3,4
        No argument for first encoding param
    """
    if not user_is_owner(event.sender_id):
        return await try_delete(event)
    try:
        if args and (args := args[:2]) in ("-2", "-3", "-4"):
            return await reffmpeg2(event, args, client)
        atomic_write_text(ffmpeg_file, str(conf.FFMPEG) + "\n")

        await save2db2(conf.FFMPEG, "ffmpeg")
        await reply_message(
            event,
            f"<b>♻️ Reset <code>ffmpeg</code> Parameters</b>\n"
            f"<pre><code>{html_escape(conf.FFMPEG)}</code></pre>",
            quote=True,
            buttons=build_copy_buttons("📋 Copy Command", str(conf.FFMPEG)),
            parse_mode="html",
        )
    except Exception as _exc:
        await logger(_exc)


async def reffmpeg2(event, args, client):
    """
    Helper function to assist <reffmpeg>
    """
    try:
        s = args[1:]
        reset_cmd = None
        if "-2" in args:
            if not conf.FFMPEG2 and not file_exists(ffmpeg_file2):
                res = f"<b>ℹ️ FFMPEG{html_escape(s)}</b> not set in <code>.env</code> or bot."
            elif file_exists(ffmpeg_file2):
                s_remove(ffmpeg_file2)
                await save2db2(None, f"ffmpeg{s}")
                res = f"<b>🗑 Deleted <code>FFMPEG{html_escape(s)}</code> params.</b>\nRun again to reset to the value in <code>.env</code>."
            else:
                reset_cmd = str(conf.FFMPEG2)
                atomic_write_text(ffmpeg_file2, reset_cmd + "\n")
                await save2db2(conf.FFMPEG2, f"ffmpeg{s}")
                res = f"<b>♻️ Reset <code>ffmpeg{html_escape(s)}</code> Parameters</b>\n<pre><code>{html_escape(reset_cmd)}</code></pre>"
        elif "-3" in args:
            if not conf.FFMPEG3 and not file_exists(ffmpeg_file3):
                res = f"<b>ℹ️ FFMPEG{html_escape(s)}</b> not set in <code>.env</code> or bot."
            elif file_exists(ffmpeg_file3):
                s_remove(ffmpeg_file3)
                await save2db2(None, f"ffmpeg{s}")
                res = f"<b>🗑 Deleted <code>FFMPEG{html_escape(s)}</code> params.</b>\nRun again to reset to the value in <code>.env</code>."
            else:
                reset_cmd = str(conf.FFMPEG3)
                atomic_write_text(ffmpeg_file3, reset_cmd + "\n")
                await save2db2(conf.FFMPEG3, f"ffmpeg{s}")
                res = f"<b>♻️ Reset <code>ffmpeg{html_escape(s)}</code> Parameters</b>\n<pre><code>{html_escape(reset_cmd)}</code></pre>"
        elif "-4" in args:
            if not conf.FFMPEG4 and not file_exists(ffmpeg_file4):
                res = f"<b>ℹ️ FFMPEG{html_escape(s)}</b> not set in <code>.env</code> or bot."
            elif file_exists(ffmpeg_file4):
                s_remove(ffmpeg_file4)
                await save2db2(None, f"ffmpeg{s}")
                res = f"<b>🗑 Deleted <code>FFMPEG{html_escape(s)}</code> params.</b>\nRun again to reset to the value in <code>.env</code>."
            else:
                reset_cmd = str(conf.FFMPEG4)
                atomic_write_text(ffmpeg_file4, reset_cmd + "\n")
                await save2db2(conf.FFMPEG4, f"ffmpeg{s}")
                res = f"<b>♻️ Reset <code>ffmpeg{html_escape(s)}</code> Parameters</b>\n<pre><code>{html_escape(reset_cmd)}</code></pre>"
        else:
            return

        ejob.reset()
        if ejob.busy:
            res += "\n<i>(Active multi-pass job keeps its snapshotted config until completion.)</i>"
        btns = build_copy_buttons("📋 Copy Command", reset_cmd) if reset_cmd else None
        await reply_message(
            event,
            res,
            quote=True,
            buttons=btns,
            parse_mode="html",
        )
    except Exception as _exc:
        await logger(_exc)


async def version2(event, args, client):
    """
    Tag a realese with what numbers you specify:
        - numbers (floats can be specified.)
        - off/disable to turn off
    Sending this command without argument will check for previous version tags and display them.
    """

    if not user_is_owner(event.sender_id):
        return await try_delete(event)
    version2 = get_var("version2")
    if not args:
        if version2:
            return await event.reply(f"**Current Tag:** `V{version2[0]}`")
        else:
            return await event.reply(
                "__Unfortunately, I can't view what doesn't exist__"
            )

    if args.casefold() == "off" or args.casefold() == "disable":
        if version2:
            tag = version2[0]
            version2.clear()
            _persist_runtime_setting("version2", [])
            return await event.reply(f"**Removed V{tag} tag Successfully!**")
        else:
            return await event.reply("__No tag found__")
    cleaned_ver = args.strip()
    if re.fullmatch(r"\d+(?:\.\d+)?", cleaned_ver):
        version2.clear()
        version2.append(cleaned_ver)
        _persist_runtime_setting("version2", [cleaned_ver])
        return await event.reply(f"**Added v{cleaned_ver} tag successfully!**")
    else:
        return await event.reply(f"Unknown argument: `{args}`")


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
            if file_exists(caption_file):
                reply = "Parse by caption is disabled."
            else:
                reply = "Parse by caption is enabled."
        elif low_arg == "anilist":
            if file_exists(parse_file):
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

    arg1, arg2 = args.split(maxsplit=1)
    if arg1.casefold() in ("bloat_guard", "bloat"):
        from bot.workers.handlers.settings import update_runtime_setting

        if arg2.casefold() in ("on", "enable", "true"):
            update_runtime_setting("bloat_guard", True)
            ratio = float(getattr(_bot, "max_output_ratio", getattr(conf, "MAX_OUTPUT_RATIO", 0.98)) or 0.98)
            reply = f"**Successfully enabled Size-Bloat Guard** (ratio threshold `{ratio:.2f}x`)."
        elif arg2.casefold() in ("off", "disable", "false"):
            update_runtime_setting("bloat_guard", False)
            reply = "**Successfully disabled Size-Bloat Guard.**"
        else:
            reply = f"Invalid argument for `{arg1}`: `{arg2}`"
        return await msg_sleep_delete(event, reply, time=20, del_rep=True)
    if arg1.casefold() in ("smart_remux", "remux"):
        from bot.workers.handlers.settings import update_runtime_setting

        if arg2.casefold() in ("on", "enable", "true"):
            update_runtime_setting("smart_remux", True)
            reply = "**Successfully enabled Smart Remux (opt-in when codec matches).**"
        elif arg2.casefold() in ("off", "disable", "false"):
            update_runtime_setting("smart_remux", False)
            reply = "**Successfully disabled Smart Remux.**"
        else:
            reply = f"Invalid argument for `{arg1}`: `{arg2}`"
        return await msg_sleep_delete(event, reply, time=20, del_rep=True)

    if arg1.casefold() in ("hw_fallback", "fallback"):
        from bot.workers.handlers.settings import update_runtime_setting

        if arg2.casefold() in ("on", "enable", "true"):
            update_runtime_setting("hw_sw_fallback", True)
            reply = "**Successfully enabled HW-to-SW encoder auto-fallback.**"
        elif arg2.casefold() in ("off", "disable", "false"):
            update_runtime_setting("hw_sw_fallback", False)
            reply = "**Successfully disabled HW-to-SW encoder auto-fallback.**"
        else:
            reply = f"Invalid argument for `{arg1}`: `{arg2}`"
        return await msg_sleep_delete(event, reply, time=20, del_rep=True)

    if arg1.casefold() == "caption":
        if arg2.casefold() in ("on", "enable"):
            if file_exists(caption_file):
                s_remove(caption_file)
                reply = "**Successfully enabled parsing caption as filename**"
            else:
                reply = "__Parsing captions as filename is already enabled__"
            _persist_runtime_setting("use_caption", True)
        elif arg2.casefold() in ("off", "disable"):
            if file_exists(caption_file):
                reply = "__Parsing captions as filename is already disabled__"
            else:
                with open(caption_file, "w"):
                    pass
                reply = "**Successfully disabled parse by caption**"
            _persist_runtime_setting("use_caption", False)
        else:
            reply = f"Invalid argument for `{arg1}`: `{arg2}`"
        await msg_sleep_delete(event, reply, time=20, del_rep=True)

    elif arg1.casefold() == "anilist":
        if arg2.casefold() in ("on", "enable"):
            if file_exists(parse_file):
                s_remove(parse_file)
                reply = "**Successfully enabled anilist parsing & auto-thumbnail**"
            else:
                reply = "__Anilist has already been enabled__"
            _persist_runtime_setting("use_anilist", True)
        elif arg2.casefold() in ("off", "disable"):
            if file_exists(parse_file):
                reply = "__Anilist is already disabled__"
            else:
                with open(parse_file, "w"):
                    pass
                reply = "**Successfully disabled anilist parsing & auto-thumbnail**"
            _persist_runtime_setting("use_anilist", False)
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
        r_file = ""
        if file_exists(rename_file):
            r_file = (safe_read_text(rename_file, "", strip=True) or "").rstrip("\n")
        rslt = args.split("|", 1)
        existing_lines = [ln for ln in r_file.split("\n") if ln.strip()] if r_file else []
        for __check in existing_lines:
            if __check.split("|")[0].casefold() == rslt[0].casefold():
                return await event.reply(
                    "__Already added.__\n" "To edit, remove and add again."
                )
        os.makedirs(os.path.dirname(rename_file) or ".", exist_ok=True)
        new_content = (r_file + "\n" + str(args)) if r_file else str(args)
        atomic_write_text(rename_file, new_content)
        n_no = len(existing_lines)
        r_file = new_content.strip()
        await save2db2(r_file, "autoname")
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
    if not file_exists(rename_file):
        return await reply_message(event, "<b>🏷 Name Filters:</b> <i>Nothing configured yet.</i>", quote=True, parse_mode="html")
    r_file = (safe_read_text(rename_file, "") or "").rstrip()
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
        if not file_exists(rename_file):
            return await event.reply("__No name filters found.__")
        r_file = safe_read_text(rename_file, "", strip=True) or ""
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

        atomic_write_text(rename_file, str(r_file))
        await save2db2(r_file, "autoname")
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
        atomic_write_text(filter_file, temp)
        await save2db2(temp, "filter")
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
        if not file_exists(filter_file):
            return await event.reply("`❌ No Filters Found!`")
        raw_fil = safe_read_text(filter_file, None)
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
        if not file_exists(filter_file):
            await event.reply("❌ No Filters Found To Delete")
            return
        s_remove(filter_file)
        await save2db2(None, "filter")
        await event.reply("`Filters Deleted!`")
    except Exception as _exc:
        await logger(_exc)
        try:
            await event.reply("Error Occurred")
        except Exception:
            pass


async def _atomic_download_replace(download_fn, dest_path: str) -> str | None:
    """Download media into a sibling temp file, verify non-empty, and atomically replace `dest_path`."""
    parent = os.path.dirname(os.path.abspath(dest_path)) or "."
    os.makedirs(parent, exist_ok=True)
    tmp_path = os.path.join(parent, f".{os.path.basename(dest_path)}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        res = await download_fn(tmp_path)
        actual = str(res) if isinstance(res, str) and os.path.isfile(res) else tmp_path
        if not os.path.isfile(actual) or os.path.getsize(actual) <= 0:
            return None
        if os.path.abspath(actual) != os.path.abspath(dest_path):
            os.replace(actual, dest_path)
        return dest_path
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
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
            if _db_utils.database:
                save_thumb_fn(thumb)
            else:
                await asyncio.to_thread(save_thumb_fn,thumb)
    except Exception as _th_exc:
        LOGS.debug(f"[thumb] Mongo mirror skipped: {_th_exc}")
    await event.reply("**Thumbnail Saved Successfully.**")


async def del_thumb(event, args, client):
    """Delete custom default thumbnail and persist deletion across restarts."""
    if not user_is_owner(event.sender_id):
        return await try_delete(event)
    had_thumb = bool(thumb and file_exists(thumb))
    s_remove(thumb)
    persisted = False
    try:
        import bot.utils.db_utils as _db_utils

        del_thumb_fn = getattr(_db_utils, "delete_thumb_store", None)
        if callable(del_thumb_fn):
            if _db_utils.database:
                del_thumb_fn()
            else:
                await asyncio.to_thread(del_thumb_fn)
            persisted = True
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


async def pause(event, args, client):
    """
    Pause bot;
    Prevent bot from encoding for a specified duration.
    muxing and renaming are not paused.
    Arguments:
        - A number
            • for instance: /pause 900 to pause for 900 seconds or;
              /pause 0 to pause indefinitely till you cancel with /pause off"
        - off/disable (To unpause)
        - no argument; (To check state)
    """
    if not user_is_owner(event.sender_id):
        return await try_delete(event)
    try:
        action = str(args or "").strip().casefold()
        if action == "drain":
            if "maintenance" in _bot.paused:
                return await event.reply("Already drained and paused.")
            _bot.draining = True
            _bot.drain_owner = event.sender_id
            return await event.reply("Draining active work. New jobs will wait.")
        if action in ("cancel", "off", "disable") and (_bot.draining or "maintenance" in _bot.paused):
            _bot.draining = False
            _bot.paused[:] = [p for p in _bot.paused if p != "maintenance"]
            return await event.reply("Maintenance pause cancelled.")
        if action == "cancel":
            return await event.reply("No drain in progress.")
        if not args:
            if _bot.draining or "maintenance" in _bot.paused:
                return await event.reply("Draining" if _bot.draining else "Drained and paused")
            if 0 in _bot.paused:
                reply = "**Pause Status:** `Bot is currently paused.`"
            elif dl_pause in _bot.paused:
                if has_active_pause_lease(dl_pause):
                    reply = "**Pause Status:** `Temporarily paused during multi-link ingestion (dl_pause).`"
                else:
                    reply = "**Pause Status:** `Stale internal download pause (dl_pause) is blocking queue. Use /pause off to clear.`"
            elif get_pause_status() is not None:
                reply = f"**Pause Status:** `Internal pause state active: {get_pause_status()}`"
            else:
                reply = "**Pause Status:** `Bot is not paused.`"
            return await event.reply(reply)
        elif args.casefold() in ("disable", "off"):
            from bot.workers.auto.schedule import WINDOW_PAUSE_STATUS

            if 0 in _bot.paused:
                entime.stop_timer()
                reply = "**Pausing Cancelled**"
            elif dl_pause in _bot.paused:
                if has_active_pause_lease(dl_pause):
                    reply = "**Cannot unpause:** `Multi-link ingestion (dl_pause) is actively running.`"
                else:
                    _bot.paused[:] = [x for x in _bot.paused if x != dl_pause]
                    reply = "**Cleared stale internal download pause (`dl_pause`).**"
            elif WINDOW_PAUSE_STATUS in _bot.paused:
                reply = (
                    "**Bot is paused by the scheduled `/window` pause.**\n"
                    "Use `/window off` to disable the active schedule window."
                )
            else:
                reply = "**Bot was not paused**"
            return await event.reply(reply)
        elif not args.isdigit():
            return await event.reply("No clue as to what " f"'`{args}`' means.")
        args = int(args)
        if args == 0:
            reply = "**Bot has been paused indefinitely.**"
        else:
            reply = f"`Bot has been paused for {time_formatter(args)}`"
        event2 = await event.reply(reply)
        l_msg = await bc_msg(reply, event.sender_id, [event2])
        if not args:
            entime.pause_indefinitely(l_msg)
        else:
            entime.new_timer(args, l_msg)
    except Exception as _exc:
        await logger(_exc)
        try:
            await event.reply("Error Occurred")
        except Exception:
            pass


async def fc_forward(msg, args, client):
    """Forwards replied message to conf.FCHANNEL"""
    if msg.from_user:
        if not user_is_owner(msg.from_user.id):
            return
    else:
        if msg.chat.id != conf.FCHANNEL:
            return
    try:
        if not conf.FCHANNEL:
            return await msg.reply("`conf.FCHANNEL var not set.`")
        if not msg.reply_to_message:
            return await msg.reply("`Reply with a message to forward to conf.FCHANNEL`")
        f_msg = msg.reply_to_message
        await tg_gate.execute(
            f_msg.copy,
            chat_id=conf.FCHANNEL,
            priority=tg_gate.PRIORITY_NORMAL,
            max_retries=2,
        )
        rep = await msg.reply("`Forwarded succesfully.`")
        if args:
            await try_delete(msg)
            await try_delete(rep)
    except Exception as _exc:
        await logger(_exc)
        try:
            await msg.reply(f"`❌ Forward failed: {str(_exc).replace('`', '')[:300]}`")
        except Exception:
            pass


async def rss_handler(event, args, client):
    """
    Base command for rss:
        *Arguments:
            -d (TITLE): To delete already an subscribed feed.
            -e (TITLE): To edit configurations for already subscribed rss feed.
            -g (TITLE, AMOUNT): To get previous feeds for given TITLE. (Amount corresponds to AMOUNT)
            -l (NO REQUIRED ARGS) To list subscribed feeds.
            -s (TITLE, LINK): To subscribe an rss feed.

        for additional help send the above arguments with -h/--help or without additional params.
        *listed in the order priority.
    """
    if not user_is_owner(event.sender_id):
        return await try_delete(event)
    arg, args = get_args(
        ["-d", "store_true"],
        ["-e", "store_true"],
        ["-g", "store_true"],
        ["-l", "store_true"],
        ["-s", "store_true"],
        to_parse=args,
        get_unknown=True,
    )
    if not (arg.d or arg.e or arg.g or arg.l or arg.s):
        return await avoid_flood(event.reply, f"`{rss_handler.__doc__}`")
    if arg.d:
        await event_handler(
            event, del_rss, client, True, default_args=args, use_default_args=True
        )
    elif arg.e:
        await event_handler(
            event, rss_editor, client, True, default_args=args, use_default_args=True
        )
    elif arg.g:
        await event_handler(
            event, rss_get, client, True, default_args=args, use_default_args=True
        )
    elif arg.l:
        await event_handler(
            event, rss_list, client, default_args=args, use_default_args=True
        )
    elif arg.s:
        await event_handler(
            event, rss_sub, client, True, default_args=args, use_default_args=True
        )


async def rss_list(event, args, client):
    """
    Get list of subscribed rss feeds
        Args:
            None.
        Returns:
            List of subscribed rss feeds.
    """
    if not user_is_owner(event.sender_id):
        return
    async with rss_dict_lock:
        rss_items = copy.deepcopy(list(_bot.rss_dict.items()))
    if not rss_items:
        return await event.reply("<b> No subscriptions!</b>", parse_mode="html")
    list_feed = ""
    pre_event = event

    def parse_filter(ftr: str):
        if not ftr:
            return None
        return ", ".join(["(" + ", ".join(map(str, sublist)) + ")" for sublist in ftr])

    for i, (title, data) in zip(itertools.count(1), rss_items):
        list_feed += (
            f"\n\n{i}.<b>Title:</b> <code>{html_escape(title)}</code>\n"
            f"<b>Feed Url: </b><code>{html_escape(data['link'])}</code>\n"
        )
        list_feed += f"<b>Chat:</b> <code>{html_escape(data['chat'] or 'Default')}</code>\n"
        list_feed += f"<b>Command:</b> <code>{html_escape(data['command'])}</code>\n"
        list_feed += f"<b>Direct:</b> <code>{html_escape(data.get('direct', True))}</code>\n"
        list_feed += (
            f"<b>Include filter:</b> <code>{html_escape(parse_filter(data['inf']))}</code>\n"
        )
        list_feed += (
            f"<b>Exclude filter:</b> <code>{html_escape(parse_filter(data['exf']))}</code>\n"
        )
        list_feed += f"<b>Paused:</b> <code>{html_escape(data['paused'])}</code>"

    lmsg = await split_text(list_feed.strip("\n"), "\n\n", True)
    for i, msg in zip(itertools.count(1), lmsg):
        msg = f"<b>Your subscriptions</b> #{i}" + msg
        pre_event = await avoid_flood(pre_event.reply, msg, parse_mode="html")
        await asyncio.sleep(1)


async def rss_get(event, args, client):
    """
    Get the links of titles in rss:
    Arguments:
        [Title] - Title used in subscribing rss
        -a [Amount] - Amount of links to grab
    """
    if not user_is_owner(event.sender_id):
        return
    arg, args = get_args(
        "-a",
        ["-g", "store_true"],
        to_parse=args,
        get_unknown=True,
    )
    if not arg.a:
        if len(args.split()) != 2:
            return await event.reply(f"`{rss_get.__doc__}`")
        args, arg.a = args.split()
    if not arg.a.isdigit():
        return await event.reply("Second argument must be a digit.")

    title = args
    count = int(arg.a)
    async with rss_dict_lock:
        data = dict(_bot.rss_dict.get(title) or {})
    if not (data and count > 0):
        return await event.reply(f"`{rss_get.__doc__}`")
    try:
        title_esc = html_escape(title)
        imsg = await event.reply(
            f"Getting the last <b>{count}</b> item(s) from {title_esc}...",
            parse_mode="html",
        )
        pre_event = imsg
        html = await get_html(data["link"])
        rss_d = await sync_to_async(feedparse, html)
        item_info = ""
        for item_num in range(count):
            try:
                link = rss_d.entries[item_num]["links"][1]["href"]
            except IndexError:
                link = rss_d.entries[item_num]["link"]
            item_info += f"<b>Name: </b><code>{html_escape(rss_d.entries[item_num]['title'])}</code>\n"
            item_info += f"<b>Link: </b><code>{html_escape(link)}</code>\n\n"
        for msg in await split_text(item_info, "\n\n"):
            pre_event = await avoid_flood(pre_event.reply, msg, parse_mode="html")
            await asyncio.sleep(2)
        await avoid_flood(
            imsg.edit,
            f"Here are the last <b>{count}</b> item(s) from {title_esc}:",
            parse_mode="html",
        )
    except IndexError:
        await avoid_flood(
            imsg.edit, "Parse depth exceeded. Try again with a lower value."
        )
    except Exception as e:
        await logger(e)
        await avoid_flood(event.reply, f"error! - `{e!s}`")


async def rss_editor(event, args, client):
    """
    Edit subscribed rss feeds!
    simply pass the rss title with the following arguements:
        Additional args:
            -c (/command): command to prefix the rss link
            --exf (what_to_exclude): keyword of words to fiter out*
            --inf (what_to_include): keywords to include*
            --chat (chat_id)* chat to send rss overides RSS_CHAT pass 'default' to reset.
            -p () to pause the rss feed
            -r () to resume the rss feed
            --nodirect () disables rss direct
            --direct () enables rss direct

        *format = "x or y|z"
        *to unset pass 'disable' or 'off'
        where:
            or - means either of both values
            | - means and
        or '.' for current chat
        Returns:
            success message on successfully editing the rss configuration
    """
    if not user_is_owner(event.sender_id):
        return
    arg, args = get_args(
        "-c",
        "-l",
        "--exf",
        "--inf",
        "--chat",
        ["-e", "store_true"],
        ["-p", "store_true"],
        ["-r", "store_true"],
        ["--direct", "store_true"],
        ["--nodirect", "store_true"],
        to_parse=args,
        get_unknown=True,
    )
    if not args:
        return await event.reply("Please pass the title of the rss item to edit")
    rss_missing = False
    async with rss_dict_lock:
        if not _bot.rss_dict.get(args):
            rss_missing = True
        else:
            data = copy.deepcopy(_bot.rss_dict[args])
    if rss_missing:
        return await event.reply(f"Could not find rss with title - {args}.")
    if not (
        arg.c
        or arg.l
        or arg.exf
        or arg.inf
        or arg.p
        or arg.r
        or arg.chat
        or arg.direct
        or arg.nodirect
    ):
        return await event.reply("Please supply at least one additional arguement.")
    if arg.chat:
        for chat in arg.chat.split():
            chat = chat.split(":")[0]
            if not (chat.lstrip("-").isdigit() or chat.casefold() in ("default", ".")):
                return await avoid_flood(
                    event.reply,
                    f"Chat must be a Telegram chat id (with -100 if a group or channel) or default\nNot '{chat}'",
                )
    if arg.c:
        if not arg.c.startswith("/"):
            return await event.reply("'-c': arguement must start with '/'")
        data["command"] = arg.c
    if arg.l:
        data["link"] = arg.l
    if arg.chat:
        _default = False
        data["chat"] = []
        for chat in arg.chat.split():
            if chat == ".":
                cid = extract_chat_id(event)
                if cid is None:
                    continue
                chat = str(cid)
            if chat.casefold() != "default":
                data["chat"].append(chat)
            else:
                if _default:
                    continue
                data["chat"].append(None)
                _default = True
    if arg.direct and arg.nodirect:
        await avoid_flood(event.reply, "**Warning:** Ignoring '--direct'")
    if arg.direct or arg.nodirect:
        data["direct"] = False if arg.nodirect else arg.direct
    if arg.exf:
        exf_lists = []
        if arg.exf.casefold() not in ("disable", "off"):
            filters_list = arg.exf.split("|")
            for x in filters_list:
                y = x.split(" or ")
                exf_lists.append(y)
        data["exf"] = exf_lists
    if arg.inf:
        inf_lists = []
        if arg.inf.casefold() not in ("disable", "off"):
            filters_list = arg.inf.split("|")
            for x in filters_list:
                y = x.split(" or ")
                inf_lists.append(y)
        data["inf"] = inf_lists
    if arg.p:
        data["paused"] = True
    elif arg.r:
        data["allow_rss_spam"] = True
        data["paused"] = False
        if scheduler.state == 2:
            scheduler.resume()
        elif not scheduler.running:
            schedule_rss()
            scheduler.start()
    rss_missing_after = False
    async with rss_dict_lock:
        if args not in _bot.rss_dict:
            rss_missing_after = True
        else:
            _bot.rss_dict[args].update(data)
            rss_snapshot = copy.deepcopy(_bot.rss_dict)
    if rss_missing_after:
        return await event.reply(f"Could not find rss with title - {args}.")
    await save2db2(rss_snapshot, "rss")
    await event.reply(
        f"Edited rss configurations for rss feed with title - `{args}` successfully!"
    )


async def del_rss(event, args, client):
    """
    Removes feed with designated title from list of subscribed feeds
        Args:
            TITLE (str): subscribed rss feed title to remove


        Returns:
            Success message on successfull removal
            Not found message if TITLE passed was not found
    """
    if not user_is_owner(event.sender_id):
        return
    rss_missing = False
    async with rss_dict_lock:
        if not _bot.rss_dict.get(args):
            rss_missing = True
        else:
            _bot.rss_dict.pop(args, None)
            rss_snapshot = copy.deepcopy(_bot.rss_dict)
    if rss_missing:
        return await event.reply(f"'{args}' not found in list of subscribed rss feeds!")
    msg = f"Succesfully removed '{args}' from subscribed feeds!"
    await save2db2(rss_snapshot, "rss")
    await event.reply(msg)
    await logger(e=msg)


async def rss_sub(event, args, client):
    """
    Subscribe rss feeds!
    simply pass the rss link with the following arguements:
        Args:
            -t (TITLE): New Title of the subscribed rss feed [Required]
            -c (/command): command to prefix the rss link [Required]

            [Optional]
            --exf (what_to_exclude): keyword of words to fiter out*
            --inf (what_to_include): keywords to include*
            -p () to pause the rss feed
            -r () to resume the rss feed
            --chat (chat_id)* chat to send feeds
            --nodirect () to disable rss message getting passed directly* to bot
            --direct () to enable the above
                if not specified, defaults to RSS_DIRECT env.

        *format = "x or y|z"
        where:
            or - means either of both values
            | - means and
        * --chat:
            also accepts '.' for current chat and 'default' which is the same as not specifying; defaults to RSS_CHAT
            also accepts topics send with '{chat_id}:{topic_id}'
        *only leech and qbleech commands are passed
        Returns:
            success message on successfully editing the rss configuration
    """
    if not user_is_owner(event.sender_id):
        return
    arg, args = get_args(
        "-c",
        "-t",
        "--exf",
        "--inf",
        "--chat",
        ["--direct", "store_true"],
        ["--nodirect", "store_true"],
        ["-p", "store_true"],
        ["-r", "store_true"],
        ["-s", "store_true"],
        to_parse=args,
        get_unknown=True,
    )
    if not (arg.c and arg.t and args):
        return await event.reply(f"`{rss_sub.__doc__}`")
    feed_link = args
    title = arg.t
    if not arg.c.startswith("/"):
        return await event.reply("'-c': arguement must start with '/'")
    if arg.chat:
        for chat in arg.chat.split():
            chat = chat.split(":")[0]
            if not (chat.lstrip("-").isdigit() or chat.casefold() in ("default", ".")):
                return await avoid_flood(
                    event.reply,
                    f"Chat must be a Telegram chat id (with -100 if a group or channel) or default\nNot '{chat}'",
                )
    if arg.direct and arg.nodirect:
        await avoid_flood(event.reply, "**Warning:** Ignoring '--direct'")
    async with rss_dict_lock:
        already_subscribed = bool(_bot.rss_dict.get(title))
    if already_subscribed:
        return await avoid_flood(
            event.reply,
            f"This title **{title}** has already been subscribed!. **Please choose another title!**",
        )
    chat = []
    if arg.chat:
        _current = False
        _default = False
        for chat_ in arg.chat.split():
            if chat_ == ".":
                if _current:
                    continue
                cid = extract_chat_id(event)
                if cid is None:
                    continue
                chat_ = str(cid)
                _current = True
            if chat_.casefold() != "default":
                chat.append(chat_)
            else:
                if _default:
                    continue
                chat.append(None)
                _default = True
    else:
        chat.append(None)
    inf_lists = []
    exf_lists = []
    if arg.inf:
        filters_list = arg.inf.split("|")
        for x in filters_list:
            y = x.split(" or ")
            inf_lists.append(y)
    if arg.exf:
        filters_list = arg.exf.split("|")
        for x in filters_list:
            y = x.split(" or ")
            exf_lists.append(y)
    if arg.nodirect:
        arg.direct = False
    elif not arg.direct:
        arg.direct = conf.RSS_DIRECT
    msg = ""
    try:
        html = await get_html(feed_link)
        rss_d = await sync_to_async(feedparse, html)
        last_title = rss_d.entries[0]["title"]
        msg += "<b>Subscribed!</b>"
        msg += (
            f"\n<b>Title: </b><code>{html_escape(title)}</code>\n"
            f"<b>Feed Url: </b>{html_escape(feed_link)}"
        )
        msg += f"\n<b>latest record for </b>{html_escape(rss_d.feed.title)}:"
        msg += f"\nName: <code>{html_escape(last_title)}</code>"
        try:
            last_link = rss_d.entries[0]["links"][1]["href"]
        except IndexError:
            last_link = rss_d.entries[0]["link"]
        msg += f"\nLink:- <code>{html_escape(last_link)}</code>"
        msg += f"\n<b>Chat:- </b><code>{html_escape(arg.chat or 'Default')}</code>"
        msg += f"\n<b>Command:- </b><code>{html_escape(arg.c)}</code>"
        msg += f"\n<b>Direct:- </b><code>{html_escape(arg.direct)}</code>"
        msg += f"\n<b>Filters:-</b>\ninf: <code>{html_escape(arg.inf)}</code>\nexf: <code>{html_escape(arg.exf)}</code>"
        is_paused = bool(arg.p and not arg.r)
        msg += f"\n<b>Paused:- </b><code>{is_paused}</code>"
        rss_dup = False
        async with rss_dict_lock:
            if _bot.rss_dict.get(title):
                rss_dup = True
            else:
                _bot.rss_dict[title] = {
                    "link": feed_link,
                    "last_feed": last_link,
                    "last_title": last_title,
                    "chat": chat,
                    "command": arg.c,
                    "direct": arg.direct,
                    "inf": inf_lists,
                    "exf": exf_lists,
                    "paused": is_paused,
                }
                rss_snapshot = copy.deepcopy(_bot.rss_dict)
        if rss_dup:
            return await avoid_flood(
                event.reply,
                f"This title **{title}** has already been subscribed!. **Please choose another title!**",
            )
        await logger(
            e="Rss Feed Added:"
            f"\nby:- {event.sender_id}"
            f"\ntitle:- {title}"
            f"\nlink:- {feed_link}"
            f"\nchat:- {arg.chat}"
            f"\ncommand:- {arg.c}"
            f"\ndirect:- {arg.direct}"
            f"\ninclude filter:- {arg.inf}"
            f"\nexclude filter:- {arg.exf}"
            f"\npaused:- {is_paused}"
        )
    except (IndexError, AttributeError) as e:
        emsg = f"The link: {feed_link} doesn't seem to be a RSS feed or it's region-blocked!"
        await avoid_flood(event.reply, emsg + "\nError: " + str(e))
    except Exception as e:
        await logger(e)
        return await avoid_flood(event.reply, str(e))
    await save2db2(rss_snapshot, "rss")
    if msg:
        await avoid_flood(event.reply, msg, parse_mode="html")
    if is_paused:
        return
    if scheduler.state == 2:
        scheduler.resume()
    elif not scheduler.running:
        schedule_rss()
        scheduler.start()


async def preset_cmd(event, args, client):
    """
    Manage named encoding presets and switch active `ffmpeg.txt`.
    Usage:
      /preset                         Show interactive preset switcher panel
      /preset stats                   Compare retained encoding history
      /preset save <name> <cmd>       Save custom preset (reply or inline args)
      /preset load <name>             Activate preset immediately as default FFmpeg
      /preset del <name>              Remove a saved/built-in preset
    """
    sender_id = getattr(event, "sender_id", None)
    if not user_is_allowed(sender_id):
        return await try_delete(event)

    raw = (args or "").strip()
    if not raw or raw.casefold() == "list":
        text, buttons = build_presets_view()
        return await reply_message(
            event, text, buttons=buttons, quote=True, parse_mode="html", disable_preview=True
        )

    parts = raw.split(maxsplit=2)
    action = parts[0].casefold()

    if action == "stats":
        from bot.utils.smart_ops import stats_pages

        for page in stats_pages((_bot.encode_history or {}).get("records", [])):
            await reply_message(event, f"<pre>{html_escape(page)}</pre>", parse_mode="html")
        return

    if action == "save":
        if not user_is_owner(sender_id):
            return await reply_message(
                event, "<b>🔒 Only the owner can save presets.</b>", quote=True, parse_mode="html"
            )
        if len(parts) < 2:
            return await reply_message(
                event,
                "<b>Usage:</b> <code>/preset save &lt;name&gt; &lt;ffmpeg_args&gt;</code>",
                quote=True,
                parse_mode="html",
            )
        name = parts[1]
        cmd_txt = parts[2].strip() if len(parts) >= 3 else ""
        do_check = False
        if name == "--check":
            do_check = True
            sub_p = cmd_txt.split(maxsplit=1)
            name = sub_p[0] if sub_p else ""
            cmd_txt = sub_p[1].strip() if len(sub_p) > 1 else ""
        elif cmd_txt == "--check" or cmd_txt.startswith("--check "):
            do_check = True
            cmd_txt = cmd_txt[len("--check"):].strip()
        if not cmd_txt and getattr(event, "is_reply", False):
            rep = await event.get_reply_message()
            cmd_txt = (getattr(rep, "text", None) or getattr(rep, "raw_text", None) or "").strip()
        from bot.workers.encoders.encode import sanitize_ffmpeg_template

        cmd_txt = sanitize_ffmpeg_template(cmd_txt)
        if do_check:
            from bot.utils.preset_utils import validate_ffmpeg_template

            ok, elapsed_s, detail = await validate_ffmpeg_template(cmd_txt)
            if not ok:
                return await reply_message(
                    event,
                    f"<b>❌ Preset Dry-Run Failed (<code>{elapsed_s:.2f}s</code>) — Not Saved</b>\n"
                    f"<pre><code>{html_escape(detail)}</code></pre>",
                    quote=True,
                    parse_mode="html",
                )
        try:
            saved = save_preset(name, cmd_txt)
        except ValueError as exc:
            return await reply_message(
                event, f"<b>🚨 Invalid preset:</b> <code>{html_escape(str(exc))}</code>", quote=True, parse_mode="html"
            )
        text, buttons = build_presets_view(
            selected=saved["name"],
            note=f"💾 Saved preset <code>{html_escape(saved['name'])}</code>.",
        )
        return await reply_message(
            event, text, buttons=buttons, quote=True, parse_mode="html", disable_preview=True
        )

    if action in ("load", "use", "apply"):
        if not user_is_owner(sender_id):
            return await reply_message(
                event, "<b>🔒 Only the owner can activate presets.</b>", quote=True, parse_mode="html"
            )
        if len(parts) < 2:
            return await reply_message(
                event, "<b>Usage:</b> <code>/preset load &lt;name&gt;</code>", quote=True, parse_mode="html"
            )
        try:
            entry = await activate_preset(parts[1])
        except KeyError:
            return await reply_message(
                event,
                f"<b>❓ Unknown preset:</b> <code>{html_escape(parts[1])}</code>",
                quote=True,
                parse_mode="html",
            )
        text, buttons = build_presets_view(
            selected=entry["name"],
            note=f"✅ Activated preset <code>{html_escape(entry['name'])}</code>.",
        )
        return await reply_message(
            event, text, buttons=buttons, quote=True, parse_mode="html", disable_preview=True
        )

    if action in ("del", "delete", "rm"):
        if not user_is_owner(sender_id):
            return await reply_message(
                event, "<b>🔒 Only the owner can delete presets.</b>", quote=True, parse_mode="html"
            )
        if len(parts) < 2:
            return await reply_message(
                event, "<b>Usage:</b> <code>/preset del &lt;name&gt;</code>", quote=True, parse_mode="html"
            )
        try:
            deleted = delete_preset(parts[1])
        except ValueError as exc:
            return await reply_message(
                event, f"<b>🚨 Invalid name:</b> <code>{html_escape(str(exc))}</code>", quote=True, parse_mode="html"
            )
        note = (
            f"🗑 Deleted preset <code>{html_escape(parts[1].lower())}</code>."
            if deleted
            else f"❓ Preset <code>{html_escape(parts[1])}</code> was not found."
        )
        text, buttons = build_presets_view(note=note)
        return await reply_message(
            event, text, buttons=buttons, quote=True, parse_mode="html", disable_preview=True
        )

    # Shorthand: `/preset <name>` inspects that preset if found
    entry = get_preset(action)
    if entry:
        text, buttons = build_presets_view(selected=entry["name"])
        return await reply_message(
            event, text, buttons=buttons, quote=True, parse_mode="html", disable_preview=True
        )

    return await reply_message(
        event,
        "<b>❓ Unknown <code>/preset</code> subcommand.</b>\n"
        "Use <code>/preset</code>, <code>/preset save &lt;name&gt; &lt;cmd&gt;</code>, "
        "<code>/preset load &lt;name&gt;</code>, or <code>/preset del &lt;name&gt;</code>.",
        quote=True,
        parse_mode="html",
    )


async def preset_callback(client, query):
    """Handle `pre_*` inline callbacks for `/preset` switcher, inspect, and delete."""
    user_id, _, _, data = extract_callback_identity(query)
    if not user_is_allowed(user_id):
        return await safe_callback_answer(query, "You're not allowed to do this!", show_alert=True)

    if data == "pre_x":
        await safe_callback_answer(query, "Closed.")
        await try_delete(getattr(query, "message", None) or query)
        return

    note = None
    selected = None
    if data == "pre_ref":
        await safe_callback_answer(query, "Presets refreshed.")
    elif data.startswith("pre_ins_"):
        target = data[len("pre_ins_"):].strip()
        if not get_preset(target):
            return await safe_callback_answer(query, "Preset not found.", show_alert=True)
        selected = target
        await safe_callback_answer(query, f"Inspecting {target}")
    elif data.startswith("pre_use_"):
        if not user_is_owner(user_id):
            return await safe_callback_answer(query, "Only the owner can activate presets!", show_alert=True)
        target = data[len("pre_use_"):].strip()
        try:
            entry = await activate_preset(target)
        except KeyError:
            return await safe_callback_answer(query, "Preset not found.", show_alert=True)
        selected = entry["name"]
        note = f"✅ Activated <code>{html_escape(entry['name'])}</code>."
        await safe_callback_answer(query, f"Activated {entry['name']}!")
    elif data.startswith("pre_del_"):
        if not user_is_owner(user_id):
            return await safe_callback_answer(query, "Only the owner can delete presets!", show_alert=True)
        target = data[len("pre_del_"):].strip()
        try:
            deleted = delete_preset(target)
        except ValueError:
            deleted = False
        if not deleted:
            return await safe_callback_answer(query, "Preset not found.", show_alert=True)
        note = f"🗑 Deleted <code>{html_escape(target)}</code>."
        await safe_callback_answer(query, f"Deleted {target}.")
    else:
        return await safe_callback_answer(query, "Unknown preset action.", show_alert=True)

    text, buttons = build_presets_view(selected=selected, note=note)
    await edit_message(
        query,
        text,
        buttons=buttons,
        force=True,
        min_interval=0.0,
        parse_mode="html",
        disable_preview=True,
    )


async def spoiler_cmd(event, args, client=None):
    """Toggle global Spoiler Privacy Mode across videos, galleries, contact sheets (photo), and samples.

    Usage:
      `/spoiler` / `/spoiler status` -> show current state
      `/spoiler on` / `/spoiler off` -> toggle globally (persisted in `.settings.json`)
    """
    if not user_is_owner(event.sender_id):
        return await try_delete(event)

    from bot.workers.handlers.settings import update_runtime_setting

    tok = str(args or "").strip().lower()
    if tok in ("on", "true", "1", "enable"):
        update_runtime_setting("spoiler_mode", True)
        return await reply_message(
            event,
            "<b>🫣 Spoiler Privacy Mode:</b> <code>🟢 ON</code>\n"
            "<i>All uploaded videos, 10-photo galleries, contact sheets (photo), and samples will be blurred.</i>",
            quote=True,
            parse_mode="html",
        )
    if tok in ("off", "false", "0", "disable"):
        update_runtime_setting("spoiler_mode", False)
        return await reply_message(
            event,
            "<b>🫣 Spoiler Privacy Mode:</b> <code>🔴 OFF</code>\n"
            "<i>You can still enable per-job spoilers with <code>-spoiler</code> on /add or /l.</i>",
            quote=True,
            parse_mode="html",
        )
    cur = bool(getattr(_bot, "spoiler_mode", getattr(conf, "UVS", False)))
    return await reply_message(
        event,
        f"<b>🫣 Spoiler Privacy Mode:</b> <code>{'🟢 ON' if cur else '🔴 OFF'}</code>\n"
        f"<b>Usage:</b> <code>/spoiler on|off</code> (or per-job <code>-spoiler</code>)",
        quote=True,
        parse_mode="html",
    )


async def watermark_cmd(event, args, client=None):
    """Configure optional text or PNG logo watermark overlay (`/wm`).

    Usage:
      `/wm` -> show current watermark status
      `/wm on` | `/wm off` | `/wm clear`
      `/wm text <label>` -> set text watermark
      `/wm pos <top-left|top-right|bottom-left|bottom-right>`
      `/wm opacity <0.1-1.0>`
      Reply to a PNG/image with `/wm set` -> save logo watermark (`fonts/watermark.png`)
    """
    if not user_is_owner(event.sender_id):
        return await try_delete(event)

    from bot.utils.watermark_utils import (
        VALID_POSITIONS,
        WATERMARK_IMG_PATH,
        is_watermark_configured,
        load_watermark_config,
        save_watermark_config,
    )

    cfg = load_watermark_config()
    raw = str(args or "").strip()
    parts = raw.split(maxsplit=1) if raw else []
    sub = parts[0].lower() if parts else ""
    rest = parts[1].strip() if len(parts) > 1 else ""

    if sub in ("on", "enable", "true", "1"):
        if not is_watermark_configured(cfg):
            return await reply_message(
                event,
                "<b>⚠️ No watermark configured yet.</b>\n"
                "Set text via <code>/wm text YourTag</code> or reply to a PNG with <code>/wm set</code>.",
                quote=True,
                parse_mode="html",
            )
        cfg["enabled"] = True
        save_watermark_config(cfg)
        return await reply_message(event, "<b>💧 Watermark:</b> <code>🟢 ON</code>", quote=True, parse_mode="html")

    if sub in ("off", "disable", "false", "0"):
        cfg["enabled"] = False
        save_watermark_config(cfg)
        return await reply_message(event, "<b>💧 Watermark:</b> <code>🔴 OFF</code>", quote=True, parse_mode="html")

    if sub in ("clear", "reset", "del", "delete"):
        old_img = str(cfg.get("image_path") or "").strip()
        cfg["enabled"] = False
        cfg["text"] = ""
        cfg["mode"] = "text"
        cfg["image_path"] = WATERMARK_IMG_PATH
        save_watermark_config(cfg)
        fonts_dir = os.path.dirname(os.path.abspath(WATERMARK_IMG_PATH))
        candidates = {WATERMARK_IMG_PATH}
        if old_img and os.path.dirname(os.path.abspath(old_img)) == fonts_dir:
            candidates.add(old_img)
        for img_p in candidates:
            if img_p and os.path.isfile(img_p):
                try:
                    os.remove(img_p)
                except OSError:
                    pass
        return await reply_message(event, "<b>🗑 Watermark cleared and disabled.</b>", quote=True, parse_mode="html")

    if sub == "text":
        if not rest:
            return await reply_message(event, "<b>Usage:</b> <code>/wm text YourLabel</code>", quote=True, parse_mode="html")
        cfg["mode"] = "text"
        cfg["text"] = rest[:60]
        save_watermark_config(cfg)
        return await reply_message(
            event,
            f"<b>💧 Text Watermark Saved:</b> <code>{html_escape(cfg['text'])}</code>\n"
            f"<i>Enable globally with <code>/wm on</code> or per job with <code>-wm</code>.</i>",
            quote=True,
            parse_mode="html",
        )

    if sub in ("pos", "position"):
        p_val = rest.lower()
        if p_val not in VALID_POSITIONS:
            return await reply_message(
                event,
                f"<b>⚠️ Invalid position.</b> Choose one of: <code>{', '.join(VALID_POSITIONS)}</code>",
                quote=True,
                parse_mode="html",
            )
        cfg["position"] = p_val
        save_watermark_config(cfg)
        return await reply_message(
            event,
            f"<b>💧 Watermark Position:</b> <code>{html_escape(p_val)}</code>",
            quote=True,
            parse_mode="html",
        )

    if sub in ("opacity", "alpha"):
        try:
            op_v = float(rest)
            if not (0.1 <= op_v <= 1.0):
                raise ValueError
        except ValueError:
            return await reply_message(
                event,
                "<b>⚠️ Opacity must be a number between <code>0.1</code> and <code>1.0</code>.</b>",
                quote=True,
                parse_mode="html",
            )
        cfg["opacity"] = round(op_v, 2)
        save_watermark_config(cfg)
        return await reply_message(
            event,
            f"<b>💧 Watermark Opacity:</b> <code>{cfg['opacity']}</code>",
            quote=True,
            parse_mode="html",
        )

    if sub == "set":
        if not getattr(event, "is_reply", False):
            return await reply_message(
                event,
                "<b>⚠️ Reply to a PNG/image</b> with <code>/wm set</code> to save a logo watermark.",
                quote=True,
                parse_mode="html",
            )
        rep = await event.get_reply_message()
        if not rep:
            return await reply_message(event, "<b>⚠️ Replied message not found.</b>", quote=True, parse_mode="html")
        dl_res = None
        try:
            if hasattr(rep, "download_media"):
                dl_res = await _atomic_download_replace(
                    lambda p: rep.download_media(file=p),
                    WATERMARK_IMG_PATH,
                )
        except Exception as exc:
            return await reply_message(
                event,
                f"<b>❌ Failed saving watermark image:</b> <code>{html_escape(str(exc))}</code>",
                quote=True,
                parse_mode="html",
            )
        if not dl_res or not os.path.isfile(dl_res):
            return await reply_message(event, "<b>⚠️ Replied message does not contain an image.</b>", quote=True, parse_mode="html")
        cfg["mode"] = "image"
        cfg["image_path"] = str(dl_res)
        save_watermark_config(cfg)
        return await reply_message(
            event,
            f"<b>💧 Image Watermark Saved</b> (<code>{html_escape(str(dl_res))}</code>)\n"
            f"<i>Enable globally with <code>/wm on</code> or per job with <code>-wm</code>.</i>",
            quote=True,
            parse_mode="html",
        )

    # Default: status card
    configured = is_watermark_configured(cfg)
    mode_desc = (
        f"Image (<code>{html_escape(cfg['image_path'])}</code>)"
        if cfg.get("mode") == "image"
        else f"Text (<code>{html_escape(cfg.get('text') or '(unset)')}</code>)"
    )
    return await reply_message(
        event,
        f"<b>💧 Watermark Status</b>\n"
        f"• <b>Enabled:</b> <code>{'🟢 ON' if cfg.get('enabled') else '🔴 OFF'}</code>\n"
        f"• <b>Configured:</b> <code>{'Yes' if configured else 'No'}</code>\n"
        f"• <b>Mode:</b> {mode_desc}\n"
        f"• <b>Position:</b> <code>{html_escape(cfg['position'])}</code> | "
        f"<b>Opacity:</b> <code>{cfg['opacity']}</code>\n\n"
        f"<b>Usage:</b>\n"
        f"<code>/wm text &lt;label&gt;</code> · <code>/wm set</code> (reply PNG)\n"
        f"<code>/wm pos bottom-right</code> · <code>/wm opacity 0.45</code> · <code>/wm on|off|clear</code>",
        quote=True,
        parse_mode="html",
    )


async def testcmd_cmd(event, args, client=None):
    """Dry-run validate an FFmpeg template against a 0.5s synthetic lavfi clip (`/testcmd`).

    Usage:
      `/testcmd` -> test current active `ffmpeg.txt`
      `/testcmd <preset_name>` -> test a saved preset
      `/testcmd <ffmpeg ... {} ... {}>` -> test an inline command (or reply to one)
    """
    if not user_is_allowed(event.sender_id):
        return await try_delete(event)

    from bot.utils.preset_utils import (
        get_active_ffmpeg_command,
        validate_ffmpeg_template,
    )

    raw = str(args or "").strip()
    if not raw and getattr(event, "is_reply", False):
        rep = await event.get_reply_message()
        raw = (getattr(rep, "text", None) or getattr(rep, "raw_text", None) or "").strip()

    label = "Inline Command"
    if not raw:
        raw = get_active_ffmpeg_command()
        label = "Active ffmpeg.txt"
    elif " " not in raw:
        pre = get_preset(raw)
        if pre and pre.get("command"):
            label = f"Preset '{pre['name']}'"
            raw = pre["command"]

    status = await reply_message(
        event,
        f"<b>🧪 Dry-Running <code>{html_escape(label)}</code></b> against 0.5s synthetic clip…",
        quote=True,
        parse_mode="html",
    )
    ok, elapsed_s, detail = await validate_ffmpeg_template(raw)
    if ok:
        out_html = (
            f"<b>✅ FFmpeg Dry-Run Passed</b> (<code>{html_escape(label)}</code>)\n"
            f"• <code>{html_escape(detail)}</code>\n"
            f"<pre><code>{html_escape(raw[:700])}</code></pre>"
        )
    else:
        out_html = (
            f"<b>❌ FFmpeg Dry-Run Failed</b> (<code>{html_escape(label)}</code> · <code>{elapsed_s:.2f}s</code>)\n"
            f"<pre><code>{html_escape(detail)}</code></pre>"
        )
    if status:
        await edit_message(status, out_html, force=True, min_interval=0.0, parse_mode="html")
    else:
        await reply_message(event, out_html, quote=True, parse_mode="html")
