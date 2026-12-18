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

import inspect

from pyrogram import filters

from . import LOGS, conf, events, pyro, re, tele
from .utils.local_db_utils import init_local_db

# Initialize before startup.before reads and prunes queue state.
if not conf.DATABASE_URL:
    init_local_db()

from .startup.after import on_startup
from .utils.bot_utils import track_background_task
from .utils.msg_utils import event_handler
from .workers.handlers.automation import autorule_cmd, capfmt_cmd, cleanname_cmd
from .workers.handlers.e_callbacks import (
    dispatch_telethon_callback,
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
    qplan_cmd,
    quiet_cmd,
    sample_cmd,
    sheet_cmd,
    split_cmd,
    tracks_cmd,
    trim_cmd,
    window_cmd,
)
from .workers.handlers.queue import (
    addqueue,
    cancel_active_encode_cmd,
    clearqueue,
    edit_batch,
    enleech,
    enleech2,
    enqueue_pencode_message,
    enselect,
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
from .workers.handlers.settings import settings_cmd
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
LOGS.info("Starting...")


######## Connect ########


try:
    res = tele.start(bot_token=conf.BOT_TOKEN)
    if inspect.isawaitable(res):
        tele.loop.run_until_complete(res)
    res = pyro.start()
    if inspect.isawaitable(res):
        tele.loop.run_until_complete(res)
except Exception as er:
    LOGS.critical(f"Fatal error starting Telegram clients: {er}", exc_info=True)
    raise


####### CMD FILTER ########
res = tele.get_me()
me = tele.loop.run_until_complete(res) if inspect.isawaitable(res) else res

LOGS.info(f"@{me.username} is ready!")


def command(commands: list, prefixes: list = ["/"]):
    unique_prefixes = list(dict.fromkeys(prefixes or ["/"]))
    parts = []
    for cmd in commands:
        effective = f"{cmd}{cmd_suffix}" if cmd_suffix else cmd
        for prefix in unique_prefixes:
            parts.append(
                rf"{re.escape(prefix)}{re.escape(effective)}(?:@{me.username})?(?!\S)"
            )
    return "|".join(parts)


####### GENERAL CMDS ########


@tele.on(events.NewMessage(pattern=command(["start"])))
async def _(e):
    await event_handler(e, start)


@tele.on(events.NewMessage(pattern=command(["ping"])))
async def _(e):
    await event_handler(e, up)


@tele.on(events.NewMessage(pattern=command(["help"])))
async def _(e):
    await event_handler(e, help_)


@tele.on(events.NewMessage(pattern=command(["showthumb"])))
async def _(e):
    await event_handler(e, getthumb)


@tele.on(events.NewMessage(pattern=command(["delthumb"])))
async def _(e):
    await event_handler(e, del_thumb)


@tele.on(events.NewMessage(pattern=command(["status"])))
async def _(e):
    await event_handler(e, status)


@tele.on(events.NewMessage(pattern=command(["health"])))
async def _(e):
    await event_handler(e, health_cmd)


####### POWER CMDS #######


@tele.on(events.NewMessage(pattern=command(["restart"])))
async def _(e):
    track_background_task(event_handler(e, restart), name=f"tele_restart_{getattr(e, 'id', 'msg')}")


@tele.on(events.NewMessage(pattern=command(["nuke"])))
async def _(e):
    await event_handler(e, nuke)


@pyro.on_message(filters.incoming & filters.command([f"update{cmd_suffix}"]))
async def _(pyro, message):
    track_background_task(update2(pyro, message), name=f"pyro_update_{getattr(message, 'id', 'msg')}")


@tele.on(events.NewMessage(pattern=command(["clean", "cancelall"])))
async def _(e):
    await event_handler(e, clean)


@tele.on(events.NewMessage(pattern=command(["clear"])))
async def _(e):
    await event_handler(e, clearqueue, require_args=True)


@tele.on(events.NewMessage(pattern=command(["cancel", "skip"])))
async def _(e):
    await event_handler(e, cancel_active_encode_cmd)


@tele.on(events.NewMessage(pattern=command(["permit"])))
async def _(e):
    await event_handler(e, temp_auth, pyro)


@tele.on(events.NewMessage(pattern=command(["unpermit"])))
async def _(e):
    await event_handler(e, temp_unauth, pyro)


@tele.on(events.NewMessage(pattern=command(["groupenc"])))
async def _(e):
    await event_handler(e, allowgroupenc)


@tele.on(events.NewMessage(pattern=command(["parse"])))
async def _(e):
    await event_handler(e, discap, require_args=True)


@tele.on(events.NewMessage(pattern=command(["v"])))
async def _(e):
    await event_handler(e, version2)


@tele.on(events.NewMessage(pattern=command(["filter"])))
async def _(e):
    await event_handler(e, filter_, require_args=True)


@tele.on(events.NewMessage(pattern=command(["vfilter"])))
async def _(e):
    await event_handler(e, vfilter)


@tele.on(events.NewMessage(pattern=command(["delfilter"])))
async def _(e):
    await event_handler(e, rmfilter)


@tele.on(events.NewMessage(pattern=command(["mset"])))
async def _(e):
    await event_handler(e, set_mux_args, require_args=True)


@tele.on(events.NewMessage(pattern=command(["mget"])))
async def _(e):
    await event_handler(e, get_mux_args)


@tele.on(events.NewMessage(pattern=command(["get"])))
async def _(e):
    await event_handler(e, check)


@tele.on(events.NewMessage(pattern=command(["set"])))
async def _(e):
    await event_handler(e, change, require_args=True)


@tele.on(events.NewMessage(pattern=command(["reset"])))
async def _(e):
    await event_handler(e, reffmpeg)


@tele.on(events.NewMessage(pattern=command(["lock", "pause"])))
async def _(e):
    await event_handler(e, pause)


@tele.on(events.NewMessage(pattern=command(["rss"])))
async def _(e):
    await event_handler(e, rss_handler, require_args=True)


######## Authoritative Callbacks #########

register_authoritative_callback_handlers(pyro)


@tele.on(events.callbackquery.CallbackQuery())
async def _(e):
    await dispatch_telethon_callback(e)


########## Direct ###########




@tele.on(events.NewMessage(pattern=command(["leech", "l"])))
async def _(e):
    await event_handler(e, enleech, pyro)


@tele.on(events.NewMessage(pattern=command(["qbleech", "ql"])))
async def _(e):
    await event_handler(e, enleech2, pyro)


@tele.on(events.NewMessage(pattern=command(["list"], ["/", "!"])))
async def _(e):
    await event_handler(e, en_list, pyro, require_args=True)


@tele.on(events.NewMessage(pattern=command(["select", "s"])))
async def _(e):
    await event_handler(e, enselect, pyro, require_args=True)


@tele.on(events.NewMessage(pattern=command(["add", "releech"])))
async def _(e):
    await event_handler(e, addqueue, pyro)


@tele.on(events.NewMessage(pattern=command(["m", "mediainfo"])))
async def _(e):
    await event_handler(e, getminfo, pyro)


@tele.on(events.NewMessage(pattern=command(["download", "dl"], ["/", "!"])))
async def _(e):
    await event_handler(e, en_download, pyro)


@tele.on(events.NewMessage(pattern=command(["upload", "ul"], ["/", "!"])))
async def _(e):
    await event_handler(e, en_upload, pyro, require_args=True)


@tele.on(events.NewMessage(pattern=command(["rename", "rn"], ["/", "!"])))
async def _(e):
    await event_handler(e, en_rename, pyro)


@tele.on(events.NewMessage(pattern=command(["mux"], ["/", "!"])))
async def _(e):
    await event_handler(e, en_mux, pyro, require_args=True)


@tele.on(events.NewMessage(pattern=command(["sample", "highlights", "hl"])))
async def _(e):
    await event_handler(e, sample_cmd, pyro)


@tele.on(events.NewMessage(pattern=command(["crftest"])))
async def _(e):
    await event_handler(e, crftest_cmd, pyro)


@tele.on(events.NewMessage(pattern=command(["trim"])))
async def _(e):
    await event_handler(e, trim_cmd, pyro)


@tele.on(events.NewMessage(pattern=command(["split"])))
async def _(e):
    await event_handler(e, split_cmd, pyro)


@tele.on(events.NewMessage(pattern=command(["tracks"])))
async def _(e):
    await event_handler(e, tracks_cmd, pyro)


@tele.on(events.NewMessage(pattern=command(["diff"])))
async def _(e):
    await event_handler(e, diff_cmd, pyro)


@tele.on(events.NewMessage(pattern=command(["norm"])))
async def _(e):
    await event_handler(e, norm_cmd, pyro)


@tele.on(events.NewMessage(pattern=command(["hardsub"])))
async def _(e):
    await event_handler(e, hardsub_cmd, pyro)


@tele.on(events.NewMessage(pattern=command(["compare"])))
async def _(e):
    await event_handler(e, compare_cmd, pyro)


@tele.on(events.NewMessage(pattern=command(["digest"])))
async def _(e):
    await event_handler(e, digest_cmd, pyro)


@tele.on(events.NewMessage(pattern=command(["abtest"])))
async def _(e):
    await event_handler(e, abtest_cmd, pyro)


@tele.on(events.NewMessage(pattern=command(["history", "estats"])))
async def _(e):
    await event_handler(e, history_cmd, pyro)


@tele.on(events.NewMessage(pattern=command(["disk"])))
async def _(e):
    await event_handler(e, disk_cmd, pyro)


@tele.on(events.NewMessage(pattern=command(["quiet"])))
async def _(e):
    await event_handler(e, quiet_cmd, pyro)


@tele.on(events.NewMessage(pattern=command(["failed"])))
async def _(e):
    await event_handler(e, failed_cmd, pyro)


@tele.on(events.NewMessage(pattern=command(["preset"])))
async def _(e):
    await event_handler(e, preset_cmd, pyro)


@tele.on(events.NewMessage(pattern=command(["window"])))
async def _(e):
    await event_handler(e, window_cmd, pyro)


@tele.on(events.NewMessage(pattern=command(["sheet"])))
async def _(e):
    await event_handler(e, sheet_cmd, pyro)


@tele.on(events.NewMessage(pattern=command(["settings"])))
async def _(e):
    await event_handler(e, settings_cmd, pyro)


@tele.on(events.NewMessage(pattern=command(["spoiler"])))
async def _(e):
    await event_handler(e, spoiler_cmd, pyro)


@tele.on(events.NewMessage(pattern=command(["wm"])))
async def _(e):
    await event_handler(e, watermark_cmd, pyro)


@tele.on(events.NewMessage(pattern=command(["testcmd"])))
async def _(e):
    await event_handler(e, testcmd_cmd, pyro)


@tele.on(events.NewMessage(pattern=command(["autorule"])))
async def _(e):
    await event_handler(e, autorule_cmd, pyro)


@tele.on(events.NewMessage(pattern=command(["capfmt"])))
async def _(e):
    await event_handler(e, capfmt_cmd, pyro)


@tele.on(events.NewMessage(pattern=command(["cleanname"])))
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




@tele.on(events.NewMessage(pattern=command(["airing"])))
async def _(e):
    await event_handler(e, en_airing, require_args=True)


@tele.on(events.NewMessage(pattern=command(["anime"])))
async def _(e):
    await event_handler(e, en_anime, require_args=True)


@tele.on(events.NewMessage(pattern=command(["setrename"])))
async def _(e):
    await event_handler(e, custom_rename, require_args=True)


@tele.on(events.NewMessage(pattern=command(["name"])))
async def _(e):
    await event_handler(e, auto_rename, require_args=True)


@tele.on(events.NewMessage(pattern=command(["vname"])))
async def _(e):
    await event_handler(e, v_auto_rename)


@tele.on(events.NewMessage(pattern=command(["delname"])))
async def _(e):
    await event_handler(e, del_auto_rename, require_args=True)


@tele.on(events.NewMessage(pattern=command(["queue"], ["/", "!"])))
async def _(e):
    await event_handler(e, listqueue)


@tele.on(events.NewMessage(pattern=command(["top"], ["/", "!"])))
async def _(e):
    await event_handler(e, promote_queue)


@tele.on(events.NewMessage(pattern=command(["sortq"], ["/", "!"])))
async def _(e):
    await event_handler(e, sort_queue)


@tele.on(events.NewMessage(pattern=command(["move"], ["/", "!"])))
async def _(e):
    await event_handler(e, move_queue)


@tele.on(events.NewMessage(pattern=command(["qplan"])))
async def _(e):
    await event_handler(e, qplan_cmd, pyro)


@tele.on(events.NewMessage(pattern=command(["qfilter"], ["/", "!"])))
async def _(e):
    await event_handler(e, qfilter_cmd)


@tele.on(events.NewMessage(pattern=command(["qbulk"], ["/", "!"])))
async def _(e):
    await event_handler(e, qbulk_cmd)


@tele.on(events.NewMessage(pattern=command(["qundo"], ["/", "!"])))
async def _(e):
    await event_handler(e, qundo_cmd)


@tele.on(events.NewMessage(pattern=command(["qexport"], ["/", "!"])))
async def _(e):
    await event_handler(e, qexport_cmd, pyro)


@tele.on(events.NewMessage(pattern=command(["qimport"], ["/", "!"])))
async def _(e):
    await event_handler(e, qimport_cmd, pyro)


@tele.on(events.NewMessage(pattern=command(["batch", "gb"])))
async def _(e):
    await event_handler(e, edit_batch, pyro)


######## DEBUG #########


@tele.on(events.NewMessage(pattern=command(["logs"])))
async def _(e):
    await event_handler(e, getlogs)


########## AUTO ###########


@tele.on(events.NewMessage(incoming=True))
async def _(e):
    await event_handler(e, save_thumb, disable_help=True)


@pyro.on_message(filters.incoming & (filters.video | filters.document))
async def _(pyro, message):
    enqueue_pencode_message(message)


########### Start ############

LOGS.info(f"{getattr(me, 'first_name', 'Bot')} has started.")
with tele:
    try:
        tele.loop.run_until_complete(on_startup())
        tele.loop.run_forever()
    except (KeyboardInterrupt, SystemExit):
        LOGS.info("Bot shutdown requested.")
    except RuntimeError as exc:
        from bot.startup import after as _after_mod
        if "Event loop stopped before Future completed" in str(exc) and (
            getattr(_after_mod, "_terminating", False)
            or getattr(getattr(_after_mod, "_bot", None), "shutting_down", False)
        ):
            LOGS.info("Bot shutdown requested during startup wait.")
        else:
            raise
