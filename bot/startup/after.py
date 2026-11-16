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
from bot.workers.auto.status import autostat
from bot.workers.auto.transcode import thing

from bot.utils.tg_gate import tg_gate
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
        await tg_gate.execute(
            pyro.edit_message_text,
            chat_id,
            msg_id,
            msg,
            max_retries=2,
            max_wait=5.0,
            raise_on_flood=False,
        )
    except Exception as exc:
        await logger(exc)


async def onstart():
    try:
        if tg_gate.is_flooded(method="send"):
            LOGS.warning("[onstart] Skipping startup broadcast messages: Telegram 'send' cooldown active")
            return
        for i in conf.OWNER.split():
            try:
                await tg_gate.execute(
                    tele.send_message,
                    int(i),
                    f"**I'm {enquip()} {enmoji()}**",
                    max_retries=2,
                    max_wait=5.0,
                    raise_on_flood=False,
                )
            except Exception:
                pass
        if conf.LOG_CHANNEL:
            me = await tg_gate.get_cached_user(pyro, "me")
            first_name = me.first_name if me else "Bot"
            await tg_gate.execute(
                tele.send_message,
                conf.LOG_CHANNEL,
                f"**{first_name} is {enquip()} {enmoji()}**",
                max_retries=2,
                max_wait=5.0,
                raise_on_flood=False,
            )
        dev = conf.DEV or conf.LOG_CHANNEL or int(conf.OWNER.split()[0])
        try:
            await tg_gate.execute(
                tele.send_message,
                dev,
                f"**Aria2:** `{'Online' if _bot.sas else 'Offline/Not_ready'}`"
                f"\n**Qbit:** `{'Online' if _bot.sqs else 'Offline/Not_ready'}`",
                max_retries=2,
                max_wait=5.0,
                raise_on_flood=False,
            )
        except Exception as exc:
            await logger(exc)
    except Exception as exc:
        await logger(exc)


async def on_termination():
    try:
        dead_msg = f"**I'm {enquip2()} {enmoji2()}**"
        if conf.LOG_CHANNEL:
            await tg_gate.execute(
                tele.send_message,
                conf.LOG_CHANNEL,
                dead_msg,
                max_retries=1,
                max_wait=3.0,
                raise_on_flood=False,
            )
        else:
            for i in conf.OWNER.split():
                try:
                    await tg_gate.execute(
                        tele.send_message,
                        int(i),
                        dead_msg,
                        max_retries=1,
                        max_wait=3.0,
                        raise_on_flood=False,
                    )
                except Exception:
                    pass
    except Exception:
        pass
    sys.exit(0)


async def something():
    while True:
        try:
            from bot.utils.tg_gate import tg_gate
            rem = max(tg_gate.get_flood_wait_remaining(), tg_gate.get_flood_wait_remaining(method="send"))
            if rem > 0:
                await asyncio.sleep(min(rem, 15.0))
                continue

            from bot.workers.auto.transcode import get_next_processable_job

            q_id, _ = get_next_processable_job(_bot.queue)
            if not q_id:
                # If queue has items but none are processable, sleep without busy-looping
                sleep_time = 30 if _bot.queue else 2
                await asyncio.sleep(sleep_time)
                continue
            await thing()
        except asyncio.CancelledError:
            break
        except Exception as e:
            LOGS.error(f"[something] Worker error in queue loop: {e}", exc_info=True)
            await asyncio.sleep(5)


async def on_startup():
    try:
        from bot.workers.handlers.e_callbacks import log_callback_registry
        log_callback_registry()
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
    except Exception as exc:
        await logger(exc)
    _bot.started = True
