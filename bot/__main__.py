#    This file is part of the Encoder distribution.
#    Copyright (c) 2023 Danish_00, Nubuki-all
#
#    This program is free software: you can redistribute it and/or modify
#    it under the terms of the GNU General Public License as published by
#    the Free Software Foundation, version 3.
#
#    This program is distributed in the hope that it will be useful, but
#    WITHOUT ANY WARRANTY; without even the implied warranty of
#    MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the GNU
#    General Public License for more details.
#
# License can be found in
# <https://github.com/Nubuki-all/Enc/blob/main/License> .

import asyncio
import inspect
import os
from threading import Timer

from pyrogram import filters

from . import LOGS, conf, pyro, re
from .config import _bot
from .utils.local_db_utils import init_local_db

# Initialize local SQLite state before startup.before reads/hydrates state (both SQLite and MongoDB modes).
if __name__ == "__main__":
    init_local_db()

from .startup.after import on_startup
from .utils.bot_utils import track_background_task
from .utils.msg_utils import event_handler
from .utils.pyro_compat import PyroEventAdapter
from .workers.handlers.automation import autorule_cmd, capfmt_cmd, cleanname_cmd
from .workers.handlers.e_callbacks import (
    register_authoritative_callback_handlers,
)
from .workers.handlers.manage import (
    allowgroupenc,
    auto_rename,
    change,
    check,
    clean,
    custom_rename,
    del_auto_rename,
    del_thumb,
    discap,
    fc_forward,
    get_mux_args,
    nuke,
    pause,
    pauseafter,
    preset_cmd,
    reffmpeg,
    restart,
    rmfilter,
    rss_handler,
    save_thumb,
    set_mux_args,
    spoiler_cmd,
    testcmd_cmd,
    update2,
    v_auto_rename,
    version2,
    vfilter,
    watermark_cmd,
)
from .workers.handlers.config_transfer import backup_cmd
from .workers.handlers.manage import filter as filter_
from .workers.handlers.media_tools import (
    abtest_cmd,
    compare_cmd,
    crftest_cmd,
    diff_cmd,
    digest_cmd,
    disk_cmd,
    failed_cmd,
    hardsub_cmd,
    history_cmd,
    norm_cmd,
    probe_cmd,
    qplan_cmd,
    quiet_cmd,
    sample_cmd,
    sheet_cmd,
    split_cmd,
    tracks_cmd,
    trim_cmd,
    window_cmd,
)
from .workers.handlers.media_trim import preview_cmd, qinfo_cmd
from .workers.handlers.queue import (
    addqueue,
    cancel_active_encode_cmd,
    clearqueue,
    edit_batch,
    enleech,
    enleech2,
    enqueue_pencode_message,
    enselect,
    ladder_cmd,
    listqueue,
    move_queue,
    promote_queue,
    qbulk_cmd,
    qexport_cmd,
    qfilter_cmd,
    qimport_cmd,
    qundo_cmd,
    sort_queue,
)
from .workers.handlers.rebut import (
    en_airing,
    en_anime,
    en_download,
    en_list,
    en_mux,
    en_rename,
    en_upload,
    getlogs,
    getminfo,
    getthumb,
)
from .workers.handlers.settings import profile_cmd, settings_cmd
from .workers.handlers.stuff import (
    health_cmd,
    start,
    status,
    temp_auth,
    temp_unauth,
    up,
)
from .workers.handlers.stuff import help as help_

cmd_suffix = conf.CMD_SUFFIX.strip()
me = None


async def connect(client):
    result = client.start()
    if inspect.isawaitable(result):
        await result
    result = client.get_me()
    return await result if inspect.isawaitable(result) else result


def command(commands: list, prefixes=("/",)):
    unique_prefixes = list(dict.fromkeys(prefixes or ["/"]))
    parts = []
    for cmd in commands:
        effective = f"{cmd}{cmd_suffix}" if cmd_suffix else cmd
        for prefix in unique_prefixes:
            parts.append(
                rf"{re.escape(prefix)}{re.escape(effective)}(?:@{re.escape(me.username)})?(?!\S)"
            )
    return "|".join(parts)


def register_handlers(pyro, identity):
    """Install anchored commands, callbacks and independent media listeners."""
    global me
    me = identity

    def on_command(pattern):
        def register(handler):
            @pyro.on_message(filters.incoming & filters.regex(f"^(?:{pattern})"))
            async def dispatch(client, message):
                return await handler(PyroEventAdapter(message, client))

            return dispatch

        return register

    ####### GENERAL CMDS ########

    @on_command(command(["start"]))
    async def _(e):
        await event_handler(e, start)

    @on_command(command(["ping"]))
    async def _(e):
        await event_handler(e, up)

    @on_command(command(["help"]))
    async def _(e):
        await event_handler(e, help_)

    @on_command(command(["showthumb"]))
    async def _(e):
        await event_handler(e, getthumb)

    @on_command(command(["delthumb"]))
    async def _(e):
        await event_handler(e, del_thumb)

    @on_command(command(["drain"]))
    async def _(e):
        from bot.workers.handlers.stuff import drain_cmd

        await event_handler(e, drain_cmd)

    @on_command(command(["status"]))
    async def _(e):
        await event_handler(e, status)

    @on_command(command(["health"]))
    async def _(e):
        await event_handler(e, health_cmd)

    ####### POWER CMDS #######

    @on_command(command(["restart"]))
    async def _(e):
        track_background_task(
            event_handler(e, restart), name=f"pyro_restart_{getattr(e, 'id', 'msg')}"
        )

    @on_command(command(["nuke"]))
    async def _(e):
        await event_handler(e, nuke)

    @pyro.on_message(filters.incoming & filters.command([f"update{cmd_suffix}"]))
    async def _(pyro, message):
        track_background_task(
            update2(pyro, message), name=f"pyro_update_{getattr(message, 'id', 'msg')}"
        )

    @on_command(command(["clean", "cancelall"]))
    async def _(e):
        await event_handler(e, clean)

    @on_command(command(["clear"]))
    async def _(e):
        await event_handler(e, clearqueue, require_args=True)

    @on_command(command(["cancel", "skip"]))
    async def _(e):
        await event_handler(e, cancel_active_encode_cmd)

    @on_command(command(["permit"]))
    async def _(e):
        await event_handler(e, temp_auth, pyro)

    @on_command(command(["unpermit"]))
    async def _(e):
        await event_handler(e, temp_unauth, pyro)

    @on_command(command(["groupenc"]))
    async def _(e):
        await event_handler(e, allowgroupenc)

    @on_command(command(["parse"]))
    async def _(e):
        await event_handler(e, discap, require_args=True)

    @on_command(command(["v"]))
    async def _(e):
        await event_handler(e, version2)

    @on_command(command(["filter"]))
    async def _(e):
        await event_handler(e, filter_, require_args=True)

    @on_command(command(["vfilter"]))
    async def _(e):
        await event_handler(e, vfilter)

    @on_command(command(["delfilter"]))
    async def _(e):
        await event_handler(e, rmfilter)

    @on_command(command(["mset"]))
    async def _(e):
        await event_handler(e, set_mux_args, require_args=True)

    @on_command(command(["mget"]))
    async def _(e):
        await event_handler(e, get_mux_args)

    @on_command(command(["get"]))
    async def _(e):
        await event_handler(e, check)

    @on_command(command(["set"]))
    async def _(e):
        await event_handler(e, change, require_args=True)

    @on_command(command(["reset"]))
    async def _(e):
        await event_handler(e, reffmpeg)

    @on_command(command(["lock", "pause"]))
    async def _(e):
        await event_handler(e, pause)

    @on_command(command(["pauseafter"]))
    async def _(e):
        await event_handler(e, pauseafter)

    @on_command(command(["rss"]))
    async def _(e):
        await event_handler(e, rss_handler, require_args=True)

    ######## Authoritative Callbacks #########

    register_authoritative_callback_handlers(pyro)

    ########## Direct ###########

    @on_command(command(["leech", "l"]))
    async def _(e):
        await event_handler(e, enleech, pyro)

    @on_command(command(["qbleech", "ql"]))
    async def _(e):
        await event_handler(e, enleech2, pyro)

    @on_command(command(["list"], ["/", "!"]))
    async def _(e):
        await event_handler(e, en_list, pyro, require_args=True)

    @on_command(command(["select", "s"]))
    async def _(e):
        await event_handler(e, enselect, pyro, require_args=True)

    @on_command(command(["add", "releech"]))
    async def _(e):
        await event_handler(e, addqueue, pyro)

    @on_command(command(["ladder"]))
    async def _(e):
        await event_handler(e, ladder_cmd, pyro)

    @on_command(command(["m", "mediainfo"]))
    async def _(e):
        await event_handler(e, getminfo, pyro)

    @on_command(command(["download", "dl"], ["/", "!"]))
    async def _(e):
        await event_handler(e, en_download, pyro)

    @on_command(command(["upload", "ul"], ["/", "!"]))
    async def _(e):
        await event_handler(e, en_upload, pyro, require_args=True)

    @on_command(command(["rename", "rn"], ["/", "!"]))
    async def _(e):
        await event_handler(e, en_rename, pyro)

    @on_command(command(["mux"], ["/", "!"]))
    async def _(e):
        await event_handler(e, en_mux, pyro, require_args=True)

    @on_command(command(["sample", "highlights", "hl"]))
    async def _(e):
        await event_handler(e, sample_cmd, pyro)

    @on_command(command(["qinfo"]))
    async def _(e):
        await event_handler(e, qinfo_cmd, pyro)

    @on_command(command(["preview"]))
    async def _(e):
        await event_handler(e, preview_cmd, pyro)

    @on_command(command(["crftest"]))
    async def _(e):
        await event_handler(e, crftest_cmd, pyro)

    @on_command(command(["trim"]))
    async def _(e):
        await event_handler(e, trim_cmd, pyro)

    @on_command(command(["split"]))
    async def _(e):
        await event_handler(e, split_cmd, pyro)

    @on_command(command(["tracks"]))
    async def _(e):
        await event_handler(e, tracks_cmd, pyro)

    @on_command(command(["diff"]))
    async def _(e):
        await event_handler(e, diff_cmd, pyro)

    @on_command(command(["norm"]))
    async def _(e):
        await event_handler(e, norm_cmd, pyro)

    @on_command(command(["hardsub"]))
    async def _(e):
        await event_handler(e, hardsub_cmd, pyro)

    @on_command(command(["compare"]))
    async def _(e):
        await event_handler(e, compare_cmd, pyro)

    @on_command(command(["digest"]))
    async def _(e):
        await event_handler(e, digest_cmd, pyro)

    @on_command(command(["abtest"]))
    async def _(e):
        await event_handler(e, abtest_cmd, pyro)

    @on_command(command(["probe"]))
    async def _(e):
        await event_handler(e, probe_cmd, pyro)

    @on_command(command(["history", "estats", "stats"]))
    async def _(e):
        await event_handler(e, history_cmd, pyro)

    @on_command(command(["disk"]))
    async def _(e):
        await event_handler(e, disk_cmd, pyro)

    @on_command(command(["quiet"]))
    async def _(e):
        await event_handler(e, quiet_cmd, pyro)

    @on_command(command(["failed"]))
    async def _(e):
        await event_handler(e, failed_cmd, pyro)

    @on_command(command(["preset"]))
    async def _(e):
        await event_handler(e, preset_cmd, pyro)

    @on_command(command(["window"]))
    async def _(e):
        await event_handler(e, window_cmd, pyro)

    @on_command(command(["sheet"]))
    async def _(e):
        await event_handler(e, sheet_cmd, pyro)

    @on_command(command(["web"]))
    async def web_login(e):
        from bot.web.auth import web_cmd
        await event_handler(e, web_cmd, pyro)

    @on_command(command(["dashboard"]))
    async def dashboard_launch(e):
        from bot.web.telegram_webapp import dashboard_cmd
        await event_handler(e, dashboard_cmd, pyro)

    @on_command(command(["wrapped"]))
    async def wrapped_report_cmd(e):
        from bot.utils.wrapped_report import wrapped_cmd
        await event_handler(e, wrapped_cmd, pyro)

    @on_command(command(["qedit"]))
    async def _(e):
        from .workers.handlers.queue_edit import queue_edit_cmd

        await event_handler(e, queue_edit_cmd, pyro)

    @on_command(command(["profile"]))
    async def _(e):
        await event_handler(e, profile_cmd, pyro)

    @on_command(command(["backup"]))
    async def _(e):
        await event_handler(e, backup_cmd, pyro)

    @on_command(command(["settings"]))
    async def _(e):
        await event_handler(e, settings_cmd, pyro)

    @on_command(command(["spoiler"]))
    async def _(e):
        await event_handler(e, spoiler_cmd, pyro)

    @on_command(command(["wm"]))
    async def _(e):
        await event_handler(e, watermark_cmd, pyro)

    @on_command(command(["testcmd"]))
    async def _(e):
        await event_handler(e, testcmd_cmd, pyro)

    @on_command(command(["autorule", "webhook"]))
    async def _(e):
        from .utils.webhook_utils import webhook_cmd
        handler = webhook_cmd if e.text.startswith("/webhook") else autorule_cmd
        await event_handler(e, handler, pyro)

    @on_command(command(["capfmt"]))
    async def _(e):
        await event_handler(e, capfmt_cmd, pyro)

    @on_command(command(["cleanname"]))
    async def _(e):
        await event_handler(e, cleanname_cmd, pyro)

    @pyro.on_message(
        filters.incoming
        & filters.command([f"fforward{cmd_suffix}", f"forward{cmd_suffix}"])
    )
    async def _(pyro, message):
        track_background_task(
            event_handler(message, fc_forward),
            name=f"pyro_forward_{getattr(message, 'id', 'msg')}",
        )

    @on_command(command(["airing"]))
    async def _(e):
        await event_handler(e, en_airing, require_args=True)

    @on_command(command(["anime"]))
    async def _(e):
        await event_handler(e, en_anime, require_args=True)

    @on_command(command(["setrename"]))
    async def _(e):
        await event_handler(e, custom_rename, require_args=True)

    @on_command(command(["name"]))
    async def _(e):
        await event_handler(e, auto_rename, require_args=True)

    @on_command(command(["vname"]))
    async def _(e):
        await event_handler(e, v_auto_rename)

    @on_command(command(["delname"]))
    async def _(e):
        await event_handler(e, del_auto_rename, require_args=True)

    @on_command(command(["queue"], ["/", "!"]))
    async def _(e):
        await event_handler(e, listqueue)

    @on_command(command(["top"], ["/", "!"]))
    async def _(e):
        await event_handler(e, promote_queue)

    @on_command(command(["sortq"], ["/", "!"]))
    async def _(e):
        await event_handler(e, sort_queue)

    @on_command(command(["move"], ["/", "!"]))
    async def _(e):
        await event_handler(e, move_queue)

    @on_command(command(["qplan"]))
    async def _(e):
        await event_handler(e, qplan_cmd, pyro)

    @on_command(command(["qfilter"], ["/", "!"]))
    async def _(e):
        await event_handler(e, qfilter_cmd)

    @on_command(command(["qbulk"], ["/", "!"]))
    async def _(e):
        await event_handler(e, qbulk_cmd)

    @on_command(command(["qundo"], ["/", "!"]))
    async def _(e):
        await event_handler(e, qundo_cmd)

    @on_command(command(["qexport"], ["/", "!"]))
    async def _(e):
        await event_handler(e, qexport_cmd, pyro)

    @on_command(command(["qimport"], ["/", "!"]))
    async def _(e):
        await event_handler(e, qimport_cmd, pyro)

    @on_command(command(["batch", "gb"]))
    async def _(e):
        await event_handler(e, edit_batch, pyro)

    ######## DEBUG #########

    @on_command(command(["logs"]))
    async def _(e):
        await event_handler(e, getlogs)

    ########## AUTO ###########

    @pyro.on_message(filters.incoming & filters.photo, group=1)
    async def thumbnail(client, message):
        await event_handler(
            PyroEventAdapter(message, client), save_thumb, disable_help=True
        )

    @pyro.on_message(filters.incoming & (filters.video | filters.document), group=2)
    async def _(pyro, message):
        if not enqueue_pencode_message(message):
            from bot.utils.tg_gate import tg_gate

            await tg_gate.send_status_message(
                message.chat.id, message,
                "Telegram intake is busy. Please resend this file in a moment.",
                max_wait=0.5,
            )


def main():
    from .startup import after

    try:
        import uvloop
    except ImportError:
        loop = asyncio.new_event_loop()
    else:
        loop = uvloop.new_event_loop()
    asyncio.set_event_loop(loop)
    pyro.loop = loop
    try:
        try:
            identity = loop.run_until_complete(connect(pyro))
        except (OSError, RuntimeError, ValueError):
            LOGS.exception("Unable to start wzgram")
            raise
        try:
            from .workers.handlers.settings import init_settings_on_startup

            init_settings_on_startup()
        except Exception as exc:
            LOGS.warning(f"[startup] Failed to initialize settings before handlers: {exc}")
        try:
            from .utils.quarantine_utils import load as load_quarantine

            load_quarantine()
        except Exception as exc:
            LOGS.warning(f"[startup] Failed to load quarantine before handlers: {exc}")
        try:
            from .workers.auto.schedule import init_encode_window_on_startup

            init_encode_window_on_startup()
        except Exception as exc:
            LOGS.warning(f"[startup] Failed to load encode window before handlers: {exc}")
        register_handlers(pyro, identity)
        loop.run_until_complete(on_startup())
        if _bot.started:
            LOGS.info(f"{getattr(me, 'first_name', 'Bot')} has started.")
        loop.run_forever()
    except KeyboardInterrupt:
        LOGS.info("Bot shutdown requested.")
    except RuntimeError as exc:
        if (
            "Event loop stopped before Future completed" not in str(exc)
            or not after._terminating
        ):
            raise
    finally:
        # A network or filesystem thread may outlive asyncio cancellation.
        # Bound final interpreter teardown with the remaining shutdown budget.
        deadline = after._shutdown_deadline if after._terminating else None
        if deadline is None:
            deadline = loop.time() + after.SHUTDOWN_SECONDS
        watchdog = Timer(max(0.0, deadline - loop.time()) + 0.5, os._exit, (1,))
        watchdog.daemon = True
        watchdog.start()
        try:
            if pyro.is_connected and not after._terminating:
                loop.run_until_complete(after.on_termination(exit_process=False))
            pending = asyncio.all_tasks(loop)
            for task in pending:
                if not task.cancelling():
                    task.cancel()
            if pending:
                loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            loop.run_until_complete(loop.shutdown_asyncgens())
            loop.run_until_complete(loop.shutdown_default_executor())
            loop.close()
            asyncio.set_event_loop(None)
        finally:
            watchdog.cancel()


if __name__ == "__main__":
    main()
