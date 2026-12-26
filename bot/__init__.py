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
# License can be found in <
# https://github.com/Nubuki-all/Enc/blob/main/License> .
import argparse  # noqa: F401
import asyncio
import glob  # noqa: F401
import importlib  # noqa: F401
import inspect
import io  # noqa: F401
import itertools  # noqa: F401
import json  # noqa: F401
import logging
import math  # noqa: F401
import gc
import os

os.environ.setdefault("WZGRAM_MEDIA_SESSION_IDLE_TIMEOUT", "180")
os.environ.setdefault("WZGRAM_PEER_CACHE", "512")
os.environ.setdefault("WZGRAM_UPLOAD_POOL_BOT", "2")
os.environ.setdefault("WZGRAM_UPLOAD_RATE_BOT", "16")
gc.set_threshold(700, 10, 5)
import random  # noqa: F401
import re  # noqa: F401
import shlex  # noqa: F401
import shutil  # noqa: F401
import signal  # noqa: F401
import subprocess
import sys
import threading
import time
from concurrent.futures import ProcessPoolExecutor  # noqa: F401
from datetime import datetime as dt  # noqa: F401
from logging import DEBUG, INFO, basicConfig, getLogger, warning  # noqa: F401
from logging.handlers import RotatingFileHandler
from pathlib import Path  # noqa: F401

import aiohttp  # noqa: F401

try:
    from wzgram import Client, filters
    from wzgram import errors as pyro_errors
    from wzgram import utils as pyro_utils
    from wzgram.handlers import CallbackQueryHandler
    from wzgram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup
except ImportError:
    from pyrogram import Client, filters  # noqa: F401
    from pyrogram import errors as pyro_errors  # noqa: F401
    from pyrogram import utils as pyro_utils
    from pyrogram.handlers import CallbackQueryHandler  # noqa: F401
    from pyrogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup  # noqa: F401
from bot.utils.pyro_compat import Button, PyroTeleCompatClient, errors  # noqa: F401

try:
    import aria2p
except ImportError:
    aria2p = None

try:
    from qbittorrentapi import Client as qbClient
except ImportError:
    qbClient = None

from bot.utils.persistence_compat import patch_str_compat

from .config import _bot, conf

patch_str_compat()

class _LoopBoundLock:
    """Event-loop-safe asyncio.Lock proxy that re-binds cleanly when the running loop changes."""

    __slots__ = ("_lock", "_loop", "_owner")

    def __init__(self):
        self._loop = None
        self._lock = None
        self._owner = None

    def _get(self) -> asyncio.Lock:
        try:
            cur_loop = asyncio.get_running_loop()
        except RuntimeError:
            cur_loop = None
        if self._lock is None or (cur_loop is not None and self._loop is not cur_loop):
            self._loop = cur_loop
            self._lock = asyncio.Lock()
            self._owner = None
        return self._lock

    async def __aenter__(self) -> bool:
        return await self.acquire()

    async def __aexit__(self, exc_type, exc, tb) -> None:
        self.release()

    async def acquire(self) -> bool:
        res = await self._get().acquire()
        try:
            self._owner = asyncio.current_task()
        except RuntimeError:
            self._owner = None
        return res

    def release(self) -> None:
        lock = self._get()
        self._owner = None
        lock.release()

    def locked(self) -> bool:
        try:
            cur_loop = asyncio.get_running_loop()
        except RuntimeError:
            cur_loop = None
        if self._lock is None or (cur_loop is not None and self._loop is not cur_loop):
            return False
        return self._lock.locked()

    def owned_by_current_task(self) -> bool:
        if not self.locked():
            return False
        try:
            cur_task = asyncio.current_task()
        except RuntimeError:
            return False
        return cur_task is not None and self._owner is cur_task


batch_lock = _LoopBoundLock()
config_lock = _LoopBoundLock()
bot_id = conf.BOT_TOKEN.split(":", 1)[0]
botStartTime = time.time()
caption_file = "NO_CAPTION"
ffmpeg_file = "ffmpeg.txt"
ffmpeg_file2 = "ffmpeg2.txt"
ffmpeg_file3 = "ffmpeg3.txt"
ffmpeg_file4 = "ffmpeg4.txt"
mux_file = "mux.txt"
filter_file = "filter.txt"
home_dir = os.getcwd()
local_cdb = ".crf.pkl"
local_hdb = ".encode_history.pkl"
local_qdb = ".local_queue.pkl"
local_qdb2 = ".local_bqueue.pkl"
local_qmdb = ".local_qmeta.pkl"
local_rdb = ".local_rssdb.pkl"
local_tdb = ".thumb_override.pkl"
local_udb = ".t_users.pkl"
log_file_name = "Logs.txt"
parse_file = "NO_PARSE"
qb_lock = _LoopBoundLock()
queue_lock = _LoopBoundLock()
rename_file = "filters/Auto-rename.txt"
rss_dict_lock = _LoopBoundLock()
thumb = "thumb.jpg"
version_file = "version.txt"

try:
    _bot.repo_branch = (
        subprocess.check_output(["git", "rev-parse", "--abbrev-ref", "HEAD"])
        .decode()
        .strip()
        if os.path.exists(".git")
        else None
    )
except Exception:
    _bot.repo_branch = None

tgp_author = tgp_author_url = None
if conf.TELEGRAPH_AUTHOR and conf.TELEGRAPH_AUTHOR.split("|")[0].casefold() != "auto":
    tgp_author = conf.TELEGRAPH_AUTHOR.split("|")[0]

if conf.TELEGRAPH_AUTHOR and len(conf.TELEGRAPH_AUTHOR.split("|")) > 1:
    if (tgp_author_url := conf.TELEGRAPH_AUTHOR.split("|")[1]).casefold() == "auto":
        tgp_author_url = None


if "|" in conf.RELEASER:
    release_name = conf.RELEASER.split("|")[0]
    release_name_b = conf.RELEASER.split("|")[1]
elif conf.RELEASER.casefold() == "none":
    release_name = release_name_b = ""
else:
    release_name = conf.RELEASER
    release_name_b = conf.RELEASER

release_name = f"[{release_name.strip()}]" if release_name else ""
release_name_b = f"[{release_name_b.strip()}]" if release_name_b else ""

_raw_log_level = str(getattr(conf, "LOG_LEVEL", "INFO") or "INFO").strip().upper()
_resolved_log_level = getattr(logging, _raw_log_level, logging.INFO)
if not isinstance(_resolved_log_level, int):
    _resolved_log_level = logging.INFO
if getattr(conf, "LOG_VERBOSE", False):
    _resolved_log_level = logging.DEBUG

from bot.utils.log_console import make_console_handler

_log_format = "%(asctime)s - %(name)s - %(levelname)s - %(message)s"
_log_date_format = "%d-%b-%y %H:%M:%S"
logging.basicConfig(
    level=_resolved_log_level,
    format=_log_format,
    datefmt=_log_date_format,
    handlers=[
        RotatingFileHandler(log_file_name, maxBytes=20971520, backupCount=3),
        make_console_handler(
            railway=conf.IS_RAILWAY, fmt=_log_format, datefmt=_log_date_format,
        ),
    ],
)
logging.getLogger("apscheduler.executors.default").setLevel(logging.WARNING)
no_verbose = [
    "pyrogram.session.session",
    "pyrogram.session.auth",
    "pyrogram.connection.connection",
    "pyrogram.connection.transport",
    "wzgram.session.session",
    "wzgram.session.auth",
    "wzgram.connection.connection",
    "wzgram.connection.transport",
    "pymongo",
    "urllib3",
    "apscheduler",
]
if not (conf.DEV or getattr(conf, "LOG_VERBOSE", False)):
    for item in no_verbose:
        logging.getLogger(item).setLevel(logging.WARNING)
else:
    logging.getLogger("urllib3").setLevel(logging.INFO)
LOGS = logging.getLogger(__name__)
LOGS.setLevel(_resolved_log_level)

from bot.utils.time_utils import validate_display_timezone

conf.DISPLAY_TIMEZONE = validate_display_timezone(getattr(conf, "DISPLAY_TIMEZONE", "Africa/Cairo"))


# pause_types
cd_pause = "cd_pause"
dl_pause = "dl_pause"
id_pause = "id_pause"

# Temp fix for new channels
pyro_utils.MIN_CHAT_ID = -999999999999
pyro_utils.MIN_CHANNEL_ID = -100999999999999

if sys.version_info < (3, 10):
    LOGS.critical("Please use Python 3.10+")
    exit(1)


_tgp_lock = threading.Lock()
_tgp_instance = None


def get_tgp_client():
    """Lazily construct and return the shared TelegraphPoster client."""
    global _tgp_instance
    if _tgp_instance is None:
        with _tgp_lock:
            if _tgp_instance is None:
                from html_telegraph_poster import TelegraphPoster

                _tgp_instance = TelegraphPoster(
                    use_api=True, telegraph_api_url=conf.TELEGRAPH_API
                )
    return _tgp_instance


class _LazyTelegraphProxy:
    """Backward-compatible proxy deferring html_telegraph_poster import until first use."""

    def __getattr__(self, name):
        return getattr(get_tgp_client(), name)

    def __setattr__(self, name, value):
        setattr(get_tgp_client(), name, value)

    def __delattr__(self, name):
        delattr(get_tgp_client(), name)


tgp_client = _LazyTelegraphProxy()


def __getattr__(name: str):
    if name == "telegraph_errors":
        from html_telegraph_poster import errors as _tg_errors

        globals()["telegraph_errors"] = _tg_errors
        return _tg_errors
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


try:
    pyro_kwargs = {
        "sleep_threshold": max(30, int(conf.FS_THRESHOLD)),
        "workers": conf.WORKERS,
    }
    _client_params = inspect.signature(Client.__init__).parameters
    for _kw, _val in (
        ("max_concurrent_transmissions", conf.MAX_CONCURRENT_TRANSMISSIONS),
        ("max_message_cache_size", 128),
        ("max_topic_cache_size", 64),
        ("fetch_stories", False),
        ("fetch_topics", False),
    ):
        if _kw in _client_params:
            pyro_kwargs[_kw] = _val

    pyro = Client(
        "pyro",
        api_id=conf.APP_ID,
        api_hash=conf.API_HASH,
        bot_token=conf.BOT_TOKEN,
        **pyro_kwargs,
    )
    tele = PyroTeleCompatClient(pyro)
    if hasattr(pyro, "max_concurrent_transmissions"):
        pyro.max_concurrent_transmissions = conf.MAX_CONCURRENT_TRANSMISSIONS
    if hasattr(pyro, "save_file_semaphore") and pyro.save_file_semaphore is not None:
        pyro.save_file_semaphore = asyncio.Semaphore(conf.MAX_CONCURRENT_TRANSMISSIONS)
    if hasattr(pyro, "get_file_semaphore") and pyro.get_file_semaphore is not None:
        pyro.get_file_semaphore = asyncio.Semaphore(
            max(conf.TELEGRAM_DOWNLOAD_CONCURRENCY, conf.TELEGRAM_GETFILE_CONCURRENCY)
        )

    from bot.utils.tg_gate import tg_gate, tg_media_gate
    tg_gate.configure(
        min_interval=conf.TELEGRAM_CONTROL_MIN_INTERVAL,
        jitter=conf.TELEGRAM_CONTROL_JITTER,
        burst_limit=conf.TELEGRAM_CONTROL_BURST_LIMIT,
        edit_min_interval=conf.TELEGRAM_MESSAGE_EDIT_MIN_INTERVAL,
        progress_min_interval=conf.TELEGRAM_PROGRESS_MIN_INTERVAL,
        min_percent_diff=conf.PROGRESS_MIN_PERCENT_DIFF,
    )
    tg_media_gate.register_client(pyro)
    tg_media_gate.configure(
        download_concurrency=conf.TELEGRAM_DOWNLOAD_CONCURRENCY,
        upload_concurrency=conf.TELEGRAM_UPLOAD_CONCURRENCY,
        getfile_concurrency=conf.TELEGRAM_GETFILE_CONCURRENCY,
        getfile_min_interval=conf.TELEGRAM_GETFILE_MIN_INTERVAL,
        getfile_adaptive=conf.TELEGRAM_GETFILE_ADAPTIVE,
        getfile_max_interval=conf.TELEGRAM_GETFILE_MAX_INTERVAL,
        getfile_recovery_streak=conf.TELEGRAM_GETFILE_RECOVERY_STREAK,
    )
    tg_media_gate.install_session_interceptor()

    LOGS.info(
        f"[TelegramMedia] effective configuration:\n"
        f"download_concurrency={conf.TELEGRAM_DOWNLOAD_CONCURRENCY}\n"
        f"upload_concurrency={conf.TELEGRAM_UPLOAD_CONCURRENCY}\n"
        f"getfile_concurrency={conf.TELEGRAM_GETFILE_CONCURRENCY}\n"
        f"max_concurrent_transmissions={conf.MAX_CONCURRENT_TRANSMISSIONS}\n"
        f"getfile_min_interval={conf.TELEGRAM_GETFILE_MIN_INTERVAL}\n"
        f"getfile_adaptive={conf.TELEGRAM_GETFILE_ADAPTIVE}\n"
        f"getfile_max_interval={conf.TELEGRAM_GETFILE_MAX_INTERVAL}\n"
        f"getfile_recovery_streak={conf.TELEGRAM_GETFILE_RECOVERY_STREAK}"
    )

    if conf.MAX_CONCURRENT_TRANSMISSIONS > 3:
        LOGS.warning(
            f"[TelegramMedia] Warning: MAX_CONCURRENT_TRANSMISSIONS={conf.MAX_CONCURRENT_TRANSMISSIONS} "
            f"exceeds safe baseline (1-3). Railway environment override may cause Telegram connection resets or throttling."
        )
    if conf.TELEGRAM_GETFILE_CONCURRENCY > 2:
        LOGS.warning(
            f"[TelegramMedia] Warning: TELEGRAM_GETFILE_CONCURRENCY={conf.TELEGRAM_GETFILE_CONCURRENCY} "
            f"exceeds recommended safe limit (1-2). Multiple concurrent GetFile requests may trigger FloodWait."
        )
except Exception as e:
    LOGS.info("Environment vars are missing! Kindly recheck.")
    LOGS.info("Bot is quiting...")
    LOGS.info(str(e))
    exit(1)
