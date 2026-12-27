from bot.utils.file_io import file_io
import errno
import hashlib
import json
import shutil
import stat
import threading
import uuid
from collections import OrderedDict
from contextlib import asynccontextmanager

import aiofiles
from pyrogram import errors as pyro_errors

from bot import LOGS, asyncio, os, pyro, qb_lock, qbClient, queue_lock, time
from bot.config import _bot, conf
from bot.utils.bot_utils import (
    Qbit_c,
    get_aria2,
    get_queue,
    hbs,
    replace_proxy,
    sync_to_async,
    time_formatter,
    track_background_task,
)
from bot.utils.bot_utils import encode_info as einfo
from bot.utils.log_utils import log, logger
from bot.utils.os_utils import s_remove, safe_join_under
from bot.utils.queue_utils import resolve_source_msg_id
from bot.utils.tg_gate import normalize_parse_mode, tg_gate
from bot.utils.time_utils import format_eta_value
from bot.utils.ui_utils import render_transfer_card
from bot.web.progress import TransferSlot, display_basename, finish_transfer, transfer

_cache_task: asyncio.Task | None = None
_cache_dl_path: str | None = None
_cache_spawning: bool = False
_prefetch_memory_holds: int = 0
_cache_stage_path: str | None = None
_cache_target_qid = None
_self_cached_qid = None
_cache_run_token: str | None = None
_cache_progress_slot: TransferSlot | None = None
_cache_dashboard_binding: tuple[asyncio.Task, TransferSlot, int | None] | None = None
_last_dl_heartbeat_seq: int = 0
_prefetch_heartbeats: dict[object, int] = {}
_last_progress_edit: float = 0.0
_progress_editing: bool = False
_last_message_edits: dict = {}
_MAX_LAST_EDIT_ENTRIES: int = 500
_editing_messages: set = set()


from .dl_prefetch import PrefetchManager, reconcile_prefetch_with_queue
from .dl_torrent import (
    clean_aria_dl,
    rm_leech_file,
    get_qbclient,
    rm_torrent_file,
    rm_torrent_tag,
    get_files_from_torrent,
    get_leech_name,
    base_get_torrent,
    get_torrent,
)
from .dl_cache import (
    _effective_prefetch_max_ram_pct,
    _wait_prefetch_memory,
    _prefetch_stage_path,
    dashboard_ready_sizes,
    dashboard_ready_file,
    dashboard_prefetch_context,
    cancel_prefetch,
    hold_background_prefetch,
    clear_self_cache,
    _next_prefetch_target,
    cache_dl,
)
from .dl_transfer import (
    record_download_heartbeat,
    get_download_heartbeat,
    _prefetch_progress_cb,
    download2,
    progress_for_pyrogram,
)

prefetch_manager = PrefetchManager()


__all__ = (
    "LOGS",
    "OrderedDict",
    "PrefetchManager",
    "Qbit_c",
    "TransferSlot",
    "_MAX_LAST_EDIT_ENTRIES",
    "_bot",
    "_cache_dashboard_binding",
    "_cache_dl_path",
    "_cache_progress_slot",
    "_cache_run_token",
    "_cache_spawning",
    "_cache_stage_path",
    "_cache_target_qid",
    "_cache_task",
    "_editing_messages",
    "_effective_prefetch_max_ram_pct",
    "_last_dl_heartbeat_seq",
    "_last_message_edits",
    "_last_progress_edit",
    "_next_prefetch_target",
    "_prefetch_heartbeats",
    "_prefetch_memory_holds",
    "_prefetch_progress_cb",
    "_prefetch_stage_path",
    "_progress_editing",
    "_self_cached_qid",
    "_wait_prefetch_memory",
    "aiofiles",
    "asynccontextmanager",
    "asyncio",
    "base_get_torrent",
    "cache_dl",
    "cancel_prefetch",
    "clean_aria_dl",
    "clear_self_cache",
    "conf",
    "dashboard_prefetch_context",
    "dashboard_ready_file",
    "dashboard_ready_sizes",
    "display_basename",
    "download2",
    "einfo",
    "errno",
    "file_io",
    "finish_transfer",
    "format_eta_value",
    "get_aria2",
    "get_download_heartbeat",
    "get_files_from_torrent",
    "get_leech_name",
    "get_qbclient",
    "get_queue",
    "get_torrent",
    "hashlib",
    "hbs",
    "hold_background_prefetch",
    "json",
    "log",
    "logger",
    "normalize_parse_mode",
    "os",
    "prefetch_manager",
    "progress_for_pyrogram",
    "pyro",
    "pyro_errors",
    "qbClient",
    "qb_lock",
    "queue_lock",
    "reconcile_prefetch_with_queue",
    "record_download_heartbeat",
    "render_transfer_card",
    "replace_proxy",
    "resolve_source_msg_id",
    "rm_leech_file",
    "rm_torrent_file",
    "rm_torrent_tag",
    "s_remove",
    "safe_join_under",
    "shutil",
    "stat",
    "sync_to_async",
    "tg_gate",
    "threading",
    "time",
    "time_formatter",
    "track_background_task",
    "transfer",
    "uuid",
)
