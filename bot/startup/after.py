import asyncio
import signal
import sys

from bot import LOGS, pyro, tele
from bot.config import _bot, conf
from bot.fun.emojis import enmoji, enmoji2
from bot.fun.quips import enquip, enquip2
from bot.utils.bot_utils import encode_job as ejob
from bot.utils.log_utils import logger
from bot.utils.rss_utils import scheduler
from bot.media_gateway import media_gateway
from bot.workers.auto.status import autostat
from bot.workers.auto.transcode import thing

from .before import entime, version_file


async def onrestart():
    try:
        if sys.argv[1] == "restart":
            msg = "**Restarted!** "
        elif sys.argv[1].startswith("update"):
            s = sys.argv[1].split()[1]
            if s == "True":
                with open(version_file, "r") as file:
                    v = file.read()
                msg = f"**Updated to >>>** `{v}`"
            else:
                msg = "**No major update found!**\n" f"`Bot restarted! {enmoji()}`"
        else:
            return
        chat_id, msg_id = map(int, sys.argv[2].split(":"))
        await pyro.edit_message_text(chat_id, msg_id, msg)
    except Exception:
        await logger(Exception)


async def onstart():
    try:
        for i in conf.OWNER.split():
            try:
                await tele.send_message(int(i), f"**I'm {enquip()} {enmoji()}**")
            except Exception:
                pass
        if conf.LOG_CHANNEL:
            me = await pyro.get_users("me")
            await tele.send_message(
                conf.LOG_CHANNEL, f"**{me.first_name} is {enquip()} {enmoji()}**"
            )
        dev = conf.DEV or conf.LOG_CHANNEL or int(conf.OWNER.split()[0])
        try:
            await tele.send_message(
                dev,
                f"**Aria2:** `{'Online' if _bot.sas else 'Offline/Not_ready'}`"
                f"\n**Qbit:** `{'Online' if _bot.sqs else 'Offline/Not_ready'}`",
            )
        except Exception:
            await logger(Exception)
    except BaseException:
        pass


async def on_termination():
    try:
        await media_gateway.stop()
    except Exception:
        pass
    try:
        dead_msg = f"**I'm {enquip2()} {enmoji2()}**"
        if conf.LOG_CHANNEL:
            await tele.send_message(conf.LOG_CHANNEL, dead_msg)
        else:
            for i in conf.OWNER.split():
                try:
                    await tele.send_message(int(i), dead_msg)
                except Exception:
                    pass
    except Exception:
        pass
    sys.exit(0)


async def something():
    while True:
        try:
            queued_item = next(iter(_bot.queue.values()))
            uri = queued_item[2][4][1]
        except (IndexError, KeyError, StopIteration, TypeError):
            uri = None
        if uri:
            LOGS.warning(
                "Direct-link and torrent queue processing is disabled; "
                "leaving the queued job unchanged."
            )
            await asyncio.sleep(60)
            continue
        await thing()


async def on_startup():
    try:
        # Start the temporary media gateway HTTP server for remote uploads
        try:
            await media_gateway.start(port=conf.MEDIA_PORT)
        except Exception as _gw_err:
            LOGS.error(f"[startup] Failed to start Media Gateway: {_gw_err}")

        scheduler.start()
        asyncio.create_task(autostat())
        loop = asyncio.get_running_loop()
        for signame in {"SIGINT", "SIGTERM", "SIGABRT"}:
            try:
                sig = getattr(signal, signame, None)
                if sig is not None:
                    loop.add_signal_handler(
                        sig,
                        lambda: asyncio.create_task(on_termination()),
                    )
            except (NotImplementedError, AttributeError, RuntimeError):
                pass
        if len(sys.argv) == 3:
            await onrestart()
        else:
            await asyncio.sleep(1)
            await onstart()
        await entime.start()
        ejob.reset(force=True)
        await asyncio.sleep(30)
        asyncio.create_task(something())
    except Exception:
        await logger(Exception)
    _bot.started = True
