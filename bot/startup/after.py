import asyncio
import importlib
import os
import shutil
import signal
import subprocess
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

from .before import entime, version_file


aria2p = importlib.import_module("aria2p")


async def start_aria2p():
    """Connect to the local aria2 RPC daemon without adding any download."""
    try:
        aria2 = aria2p.API(
            aria2p.Client(host="http://localhost", port=conf.ARIA2_PORT, secret="")
        )
        await asyncio.to_thread(aria2.get_version)
    except Exception:
        LOGS.warning("aria2 RPC is unavailable; direct-link and torrent jobs will wait.")
        return False

    _bot.aria2 = aria2
    _bot.sas = True
    return True


async def start_qbit():
    qbit = shutil.which("qbittorrent-nox")
    if not qbit:
        LOGS.warning("qbittorrent-nox is unavailable; torrent jobs will wait.")
        return False

    commands = (
        [
            qbit,
            "-d",
            f"--webui-port={conf.QBIT_PORT}",
            f"--profile={os.getcwd()}/qbit",
        ],
        [
            qbit,
            "-d",
            f"--webui-port={conf.QBIT_PORT2}",
            f"--profile={os.getcwd()}/qbit",
            "--configuration=1",
        ],
    )
    try:
        for command in commands:
            await asyncio.to_thread(
                subprocess.run,
                command,
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
    except subprocess.CalledProcessError:
        LOGS.warning("qBittorrent failed to start; torrent jobs will wait.")
        return False

    _bot.sqs = True
    return True


async def start_rpc():
    aria2c = shutil.which("aria2c")
    if not aria2c:
        LOGS.warning("aria2c is unavailable; direct-link and torrent jobs will wait.")
        return False

    command = [
        aria2c,
        "--enable-rpc=true",
        "--rpc-max-request-size=1024M",
        f"--rpc-listen-port={conf.ARIA2_PORT}",
        "--seed-time=0",
        "--follow-torrent=mem",
        "--summary-interval=0",
        "--daemon=true",
        "--allow-overwrite=true",
        "--user-agent=Wget/1.12",
        "--max-connection-per-server=10",
        "--http-accept-gzip=true",
        "--split=10",
        "--disk-cache=40M",
        "--min-split-size=10M",
        "--optimize-concurrent-downloads=true",
    ]
    try:
        await asyncio.to_thread(
            subprocess.run,
            command,
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except subprocess.CalledProcessError:
        LOGS.warning("aria2c failed to start; direct-link and torrent jobs will wait.")
        return False

    if not _bot.started:
        await asyncio.sleep(1)
        return await start_aria2p()
    return True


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
        await thing()


async def on_startup():
    try:
        scheduler.start()
        asyncio.create_task(autostat())
        asyncio.create_task(start_rpc())
        asyncio.create_task(start_qbit())
        loop = asyncio.get_running_loop()
        for signame in {"SIGINT", "SIGTERM", "SIGABRT"}:
            loop.add_signal_handler(
                getattr(signal, signame),
                lambda: asyncio.create_task(on_termination()),
            )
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
