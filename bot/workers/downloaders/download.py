from bot.utils.file_io import file_io
import asyncio
import json
import os
import shutil
import time
from typing import Any

import aiofiles
from pyrogram import errors as pyro_errors
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from bot import LOGS, errors, pyro
from bot.config import _bot, conf
from bot.fun.emojis import enmoji2
from bot.utils.bot_utils import (
    code,
    decode,
    get_aria2,
    hbs,
    replace_proxy,
    sync_to_async,
    time_formatter,
    value_check,
)
from bot.utils.log_utils import log, logger
from bot.utils.msg_utils import (
    convert_buttons_to_pyrogram,
    edit_message,
    edit_progress_message,
    extract_chat_id,
    extract_message_id,
)
from bot.utils.os_utils import (
    file_exists,
    parse_dl,
    s_remove,
    safe_join_under,
    safe_resolve_under,
)
from bot.utils.tg_gate import normalize_parse_mode, tg_gate
from bot.utils.time_utils import format_eta_value
from bot.utils.ui_utils import html_escape, render_transfer_card, ui_button
from bot.web.progress import TransferSlot, finish_transfer, transfer

from .dl_helpers import (
    get_files_from_torrent,
    get_qbclient,
    rm_leech_file,
    rm_torrent_file,
    rm_torrent_tag,
)


from .download_metadata import (
    _styled_ikb,
    _dl_info_to_html,
    validate_pyrogram_media,
    telegram_media_size,
)
from .download_dispatch import Dispatch
from .download_direct import DirectHTTP
from .download_ytdlp import YtDlp
from .download_progress import TransferProgress


class Downloader(Dispatch, DirectHTTP, YtDlp, TransferProgress):
    """Single transfer owner shared across all downloader backends."""


__all__ = (
    "Any",
    "Downloader",
    "InlineKeyboardButton",
    "InlineKeyboardMarkup",
    "LOGS",
    "TransferSlot",
    "_bot",
    "_dl_info_to_html",
    "_styled_ikb",
    "aiofiles",
    "asyncio",
    "code",
    "conf",
    "convert_buttons_to_pyrogram",
    "decode",
    "edit_message",
    "edit_progress_message",
    "enmoji2",
    "errors",
    "extract_chat_id",
    "extract_message_id",
    "file_exists",
    "file_io",
    "finish_transfer",
    "format_eta_value",
    "get_aria2",
    "get_files_from_torrent",
    "get_qbclient",
    "hbs",
    "html_escape",
    "json",
    "log",
    "logger",
    "normalize_parse_mode",
    "os",
    "parse_dl",
    "pyro",
    "pyro_errors",
    "render_transfer_card",
    "replace_proxy",
    "rm_leech_file",
    "rm_torrent_file",
    "rm_torrent_tag",
    "s_remove",
    "safe_join_under",
    "safe_resolve_under",
    "shutil",
    "sync_to_async",
    "telegram_media_size",
    "tg_gate",
    "time",
    "time_formatter",
    "transfer",
    "ui_button",
    "validate_pyrogram_media",
    "value_check",
)
