"""
Telegram API Request Gate & FloodWait Coordinator.

Provides rate-aware execution, bounded concurrency, centralized control-plane request pacing,
adaptive FloodWait backoff, global and scoped FloodWait tracking, per-message edit spacing/coalescing,
and entity caching for Pyrogram/wzgram and Telethon operations without impacting local processing,
FFmpeg, or MTProto media transfers.
"""

import asyncio
import logging
import os
import random
import re
import time
from contextlib import asynccontextmanager
from functools import partial
from typing import Any, Callable, Dict, Optional, Tuple, Union

try:
    from pyrogram import errors as pyro_errors
except ImportError:
    pyro_errors = None

try:
    from telethon import errors as tele_errors
except ImportError:
    tele_errors = None

LOGS = logging.getLogger(__name__)

# Request priority levels
PRIORITY_HIGH = 1    # Cancellations, interactive user callbacks, critical stops, final completion
PRIORITY_NORMAL = 2  # Standard commands, completion/failure status notifications, uploads
PRIORITY_LOW = 3     # Periodic progress edits, background informational updates

# Maximum time (in seconds) the gate is permitted to sleep on FloodWait.
# Any FloodWait exceeding this value is NEVER waited out in an async sleep;
# it is immediately skipped (or raised) to prevent freezing event loops or tasks for hours.
MAX_FLOOD_SLEEP = 30.0

# Memory bounds for entity and message tracking caches
MAX_CACHE_SIZE = 500


def _categorize_method(func: Any, method_name: Optional[str] = None) -> str:
    """Categorize a Telegram API method into a functional rate-limiting scope."""
    if not method_name and func is not None:
        method_name = getattr(func, "__name__", str(func))
    name = (method_name or "").lower()
    if name in ("edit", "media_group", "send", "delete", "callback", "global", "media"):
        return name
    # Media plane operations must never be gated by control-plane locks
    if any(k in name for k in ["download_media", "upload_file", "reply_video", "reply_document", "save_file", "get_file"]):
        return "media"
    if any(k in name for k in ["edit_text", "edit_caption", "edit_reply_markup", "edit_message", "edit"]):
        return "edit"
    if "send_media_group" in name:
        return "media_group"
    if any(k in name for k in ["send_message", "send_file", "send_document", "send_video", "send_audio", "send_photo", "send", "reply", "respond", "forward", "copy"]):
        return "send"
    if any(k in name for k in ["delete", "delete_messages"]):
        return "delete"
    if any(k in name for k in ["answer", "answer_callback_query", "callback"]):
        return "callback"
    return "global"


def _safe_int(val: Any) -> Optional[int]:
    if val is None:
        return None
    try:
        return int(val)
    except (ValueError, TypeError):
        return None


def _resolve_target(func: Any, args: tuple, kwargs: dict) -> Tuple[Optional[int], Optional[int]]:
    """Attempt to extract chat_id and message_id from callable target, args, or kwargs."""
    target_obj = getattr(func, "__self__", None)
    chat_id = None
    msg_id = None
    if target_obj is not None:
        chat_id = getattr(target_obj, "chat_id", None) or getattr(getattr(target_obj, "chat", None), "id", None)
        msg_id = getattr(target_obj, "id", None) or getattr(target_obj, "message_id", None)
    if chat_id is None:
        chat_id = kwargs.get("chat_id")
    if msg_id is None:
        msg_id = kwargs.get("message_id") or kwargs.get("ids") or kwargs.get("id")
    if chat_id is None and len(args) > 0:
        chat_id = args[0]
    return _safe_int(chat_id), _safe_int(msg_id)


def _raise_flood_error(seconds: float):
    """Raise appropriate FloodWait exception based on available client library."""
    if pyro_errors:
        err = pyro_errors.FloodWait(value=int(seconds))
        err.value = seconds
        raise err
    elif tele_errors:
        raise tele_errors.FloodWaitError(request=None, capture=int(seconds))
    raise RuntimeError(f"Telegram FloodWait active ({seconds:.0f}s required)")


class TelegramMediaGate:
    """
    Centralized concurrency controller for Telegram Media Plane operations (large file downloads and uploads).
    Separates media concurrency from the control-plane pacer:
      - Enforces bounded simultaneous download tasks (TELEGRAM_DOWNLOAD_CONCURRENCY, default 2)
      - Enforces bounded simultaneous upload tasks (TELEGRAM_UPLOAD_CONCURRENCY, default 2)
      - Enforces bounded low-level chunk transmission concurrency (TELEGRAM_GETFILE_CONCURRENCY, default 1, range 1-3)
      - Enforces inter-request RPC spacing (TELEGRAM_GETFILE_MIN_INTERVAL, default 0.25s, range 0.0-2.0s)
      - Never adds artificial sleeps or delay to streaming media chunks outside of inter-RPC spacing
      - Intercepts low-level Session.invoke for upload.GetFile to prevent MTProto flood wait storms and connection resets
      - Tracks aggregate transport metrics (waits, total wait time, resets) and logs a download transport summary
    """

    def __init__(
        self,
        download_concurrency: Optional[int] = None,
        upload_concurrency: Optional[int] = None,
        getfile_concurrency: Optional[int] = None,
        getfile_min_interval: Optional[float] = None,
    ):
        if download_concurrency is None:
            env_dl = os.environ.get("TELEGRAM_DOWNLOAD_CONCURRENCY")
            if env_dl is not None:
                try:
                    self._dl_concurrency = int(env_dl)
                except (ValueError, TypeError):
                    self._dl_concurrency = 2
            else:
                self._dl_concurrency = 2
        else:
            self._dl_concurrency = int(download_concurrency)

        if upload_concurrency is None:
            env_ul = os.environ.get("TELEGRAM_UPLOAD_CONCURRENCY")
            if env_ul is not None:
                try:
                    self._ul_concurrency = int(env_ul)
                except (ValueError, TypeError):
                    self._ul_concurrency = 2
            else:
                self._ul_concurrency = 2
        else:
            self._ul_concurrency = int(upload_concurrency)

        if getfile_concurrency is None:
            env_gf = os.environ.get("TELEGRAM_GETFILE_CONCURRENCY")
            if env_gf is not None:
                try:
                    self._getfile_concurrency = int(env_gf)
                except (ValueError, TypeError):
                    self._getfile_concurrency = 1
            else:
                self._getfile_concurrency = 1
        else:
            self._getfile_concurrency = int(getfile_concurrency)

        if getfile_min_interval is None:
            env_gfi = os.environ.get("TELEGRAM_GETFILE_MIN_INTERVAL")
            if env_gfi is not None:
                try:
                    self._getfile_min_interval = float(env_gfi)
                except (ValueError, TypeError):
                    self._getfile_min_interval = 0.25
            else:
                self._getfile_min_interval = 0.25
        else:
            self._getfile_min_interval = float(getfile_min_interval)

        self._dl_concurrency = max(1, min(10, self._dl_concurrency))
        self._ul_concurrency = max(1, min(10, self._ul_concurrency))
        self._getfile_concurrency = max(1, min(3, self._getfile_concurrency))
        self._getfile_min_interval = max(0.0, min(2.0, self._getfile_min_interval))

        self._dl_semaphore = asyncio.Semaphore(self._dl_concurrency)
        self._ul_semaphore = asyncio.Semaphore(self._ul_concurrency)
        self._getfile_semaphore = asyncio.Semaphore(self._getfile_concurrency)
        self._getfile_lock = asyncio.Lock()
        self._last_getfile_time = 0.0

        # Transport aggregate counters & monitoring
        self._getfile_chunks_count = 0
        self._getfile_wait_events = 0
        self._getfile_total_wait_seconds = 0.0
        self._getfile_max_wait_seconds = 0.0
        self._connection_reset_events = 0
        self._last_wait_log_time = 0.0
        self._interceptor_installed = False

        self._setup_transport_log_listener()

    def configure(
        self,
        download_concurrency: Optional[int] = None,
        upload_concurrency: Optional[int] = None,
        getfile_concurrency: Optional[int] = None,
        getfile_min_interval: Optional[float] = None,
    ):
        """Dynamically reconfigures media download, upload, and GetFile concurrency."""
        if download_concurrency is not None:
            self._dl_concurrency = max(1, min(10, int(download_concurrency)))
            self._dl_semaphore = asyncio.Semaphore(self._dl_concurrency)
        if upload_concurrency is not None:
            self._ul_concurrency = max(1, min(10, int(upload_concurrency)))
            self._ul_semaphore = asyncio.Semaphore(self._ul_concurrency)
        if getfile_concurrency is not None:
            self._getfile_concurrency = max(1, min(3, int(getfile_concurrency)))
            self._getfile_semaphore = asyncio.Semaphore(self._getfile_concurrency)
        if getfile_min_interval is not None:
            self._getfile_min_interval = max(0.0, min(2.0, float(getfile_min_interval)))

    @asynccontextmanager
    async def download_slot(self):
        """Acquires a dedicated media download slot and logs transport summary on completion."""
        if self._dl_semaphore._value <= 0:
            LOGS.info("[TelegramMediaGate] waiting for download slot")
        async with self._dl_semaphore:
            active = self._dl_concurrency - self._dl_semaphore._value
            LOGS.info(f"[TelegramMediaGate] download slot acquired | active={active}/{self._dl_concurrency}")
            start_time = time.monotonic()
            initial_chunks = self._getfile_chunks_count
            initial_waits = self._getfile_wait_events
            initial_wait_sec = self._getfile_total_wait_seconds
            initial_resets = self._connection_reset_events
            try:
                yield
            finally:
                elapsed_dl = time.monotonic() - start_time
                dl_chunks = self._getfile_chunks_count - initial_chunks
                dl_waits = self._getfile_wait_events - initial_waits
                dl_wait_sec = self._getfile_total_wait_seconds - initial_wait_sec
                dl_resets = self._connection_reset_events - initial_resets
                LOGS.info(
                    f"[TelegramMediaGate] download completed | duration={elapsed_dl:.1f}s | "
                    f"chunks={dl_chunks} | wait_events={dl_waits} | "
                    f"total_wait={dl_wait_sec:.1f}s | max_wait={self._getfile_max_wait_seconds:.1f}s | "
                    f"resets={dl_resets}"
                )

    @asynccontextmanager
    async def upload_slot(self):
        """Acquires a dedicated media upload slot."""
        if self._ul_semaphore._value <= 0:
            LOGS.info("[TelegramMediaGate] waiting for upload slot")
        async with self._ul_semaphore:
            active = self._ul_concurrency - self._ul_semaphore._value
            LOGS.info(f"[TelegramMediaGate] upload slot acquired | active={active}/{self._ul_concurrency}")
            try:
                yield
            finally:
                pass

    @asynccontextmanager
    async def getfile_slot(self):
        """
        Acquires low-level upload.GetFile transmission slot and enforces inter-request spacing.
        Limits concurrent MTProto GetFile RPCs and spaces successive calls to avoid server throttling.
        """
        async with self._getfile_semaphore:
            if self._getfile_min_interval > 0.0:
                async with self._getfile_lock:
                    now = time.monotonic()
                    elapsed = now - self._last_getfile_time
                    if elapsed < self._getfile_min_interval:
                        to_sleep = self._getfile_min_interval - elapsed
                        await asyncio.sleep(to_sleep)
                    self._last_getfile_time = time.monotonic()
            self._getfile_chunks_count += 1
            try:
                yield
            finally:
                pass

    async def execute_download(self, func: Callable, *args: Any, **kwargs: Any) -> Any:
        async with self.download_slot():
            pfunc = partial(func, *args, **kwargs)
            return await pfunc()

    async def execute_upload(self, func: Callable, *args: Any, **kwargs: Any) -> Any:
        async with self.upload_slot():
            pfunc = partial(func, *args, **kwargs)
            return await pfunc()

    def record_transport_wait(self, wait_seconds: float):
        self._getfile_wait_events += 1
        self._getfile_total_wait_seconds += float(wait_seconds)
        if float(wait_seconds) > self._getfile_max_wait_seconds:
            self._getfile_max_wait_seconds = float(wait_seconds)

    def record_connection_reset(self):
        self._connection_reset_events += 1

    def get_transport_stats(self) -> Dict[str, Any]:
        return {
            "chunks": self._getfile_chunks_count,
            "wait_events": self._getfile_wait_events,
            "total_wait_seconds": round(self._getfile_total_wait_seconds, 2),
            "max_wait_seconds": round(self._getfile_max_wait_seconds, 2),
            "connection_resets": self._connection_reset_events,
        }

    def reset_transport_stats(self):
        self._getfile_chunks_count = 0
        self._getfile_wait_events = 0
        self._getfile_total_wait_seconds = 0.0
        self._getfile_max_wait_seconds = 0.0
        self._connection_reset_events = 0

    def get_status(self) -> Dict[str, Any]:
        return {
            "download_concurrency": self._dl_concurrency,
            "active_downloads": self._dl_concurrency - self._dl_semaphore._value,
            "upload_concurrency": self._ul_concurrency,
            "active_uploads": self._ul_concurrency - self._ul_semaphore._value,
            "getfile_concurrency": self._getfile_concurrency,
            "active_getfile": self._getfile_concurrency - self._getfile_semaphore._value,
            "getfile_min_interval": self._getfile_min_interval,
            "transport_stats": self.get_transport_stats(),
        }

    def reset(self):
        self._dl_semaphore = asyncio.Semaphore(self._dl_concurrency)
        self._ul_semaphore = asyncio.Semaphore(self._ul_concurrency)
        self._getfile_semaphore = asyncio.Semaphore(self._getfile_concurrency)
        self._getfile_lock = asyncio.Lock()
        self._last_getfile_time = 0.0
        self.reset_transport_stats()

    def install_session_interceptor(self):
        """
        Installs an in-memory runtime interceptor on Session.invoke.
        Ensures that low-level upload.GetFile RPCs are serialized and throttled
        via self.getfile_slot(), preventing MTProto connection resets and FloodWait storms.
        Non-GetFile queries pass through with zero overhead.
        Does NOT modify installed package files on disk.
        """
        if self._interceptor_installed:
            return

        sessions_to_patch = []
        try:
            import pyrogram.session.session as pyro_sess
            sessions_to_patch.append(pyro_sess.Session)
        except (ImportError, AttributeError):
            pass

        try:
            import wzgram.session.session as wz_sess
            if wz_sess.Session not in sessions_to_patch:
                sessions_to_patch.append(wz_sess.Session)
        except (ImportError, AttributeError):
            pass

        gate_ref = self

        for session_cls in sessions_to_patch:
            orig_invoke = session_cls.invoke
            if hasattr(session_cls, "_unpatched_invoke"):
                continue
            session_cls._unpatched_invoke = orig_invoke

            async def _intercepted_invoke(self_sess, query, *args, **kwargs):
                is_get_file = False
                try:
                    qid = getattr(query, "ID", None)
                    if qid in (0xBE5335BE, 3193124286, -1090333250):
                        is_get_file = True
                    elif "GetFile" in type(query).__name__:
                        is_get_file = True
                except Exception:
                    pass

                target_invoke = getattr(type(self_sess), "_unpatched_invoke", orig_invoke)
                if is_get_file:
                    async with gate_ref.getfile_slot():
                        return await target_invoke(self_sess, query, *args, **kwargs)
                else:
                    return await target_invoke(self_sess, query, *args, **kwargs)

            session_cls.invoke = _intercepted_invoke

        self._interceptor_installed = True
        LOGS.info("[TelegramMediaGate] Session.invoke interceptor installed for upload.GetFile")

    def uninstall_session_interceptor(self):
        """Restores the original Session.invoke method."""
        sessions_to_unpatch = []
        try:
            import pyrogram.session.session as pyro_sess
            sessions_to_unpatch.append(pyro_sess.Session)
        except (ImportError, AttributeError):
            pass

        try:
            import wzgram.session.session as wz_sess
            if wz_sess.Session not in sessions_to_unpatch:
                sessions_to_unpatch.append(wz_sess.Session)
        except (ImportError, AttributeError):
            pass

        for session_cls in sessions_to_unpatch:
            if hasattr(session_cls, "_unpatched_invoke"):
                session_cls.invoke = session_cls._unpatched_invoke
                delattr(session_cls, "_unpatched_invoke")

        self._interceptor_installed = False

    def _setup_transport_log_listener(self):
        """Installs a non-intrusive logging observer for Pyrogram transport throttle warnings."""
        gate_ref = self

        class _TransportFilter(logging.Filter):
            def filter(self, record: logging.LogRecord) -> bool:
                try:
                    msg = record.getMessage()
                    if "Waiting for" in msg and "required by" in msg:
                        now = time.monotonic()
                        m = re.search(
                            r'Waiting for\s+([\d\.]+)\s+seconds before continuing \(required by "([^"]+)"\)',
                            msg,
                        )
                        if m:
                            wait_raw = m.group(1)
                            wait_sec = float(wait_raw)
                            query_name = m.group(2)
                            gate_ref.record_transport_wait(wait_sec)
                            if now - gate_ref._last_wait_log_time >= 1.0:
                                gate_ref._last_wait_log_time = now
                                LOGS.warning(
                                    f"[TelegramMediaGate] Telegram transport wait detected | method={query_name} | wait={wait_raw}s"
                                )
                        else:
                            if now - gate_ref._last_wait_log_time >= 1.0:
                                gate_ref._last_wait_log_time = now
                                LOGS.warning(f"[TelegramMediaGate] Telegram transport wait detected: {msg}")
                    elif "Connection closed by the server" in msg or "Connection reset by peer" in msg:
                        gate_ref.record_connection_reset()
                except Exception:
                    pass
                return True

        for logger_name in ("pyrogram.session.session", "wzgram.session.session", "pyrogram"):
            target_logger = logging.getLogger(logger_name)
            if not any(isinstance(f, _TransportFilter) for f in target_logger.filters):
                target_logger.addFilter(_TransportFilter())


class TelegramGate:
    """
    Lightweight concurrency, centralized request pacer, and FloodWait coordinator
    for Telegram API operations.
    Maintains separate cooldown tracking for edit vs general RPCs to ensure a long
    FloodWait on message edits never blocks essential bot operations or local workers.
    Enforces smooth inter-request spacing and adaptive FloodWait backoff.
    """

    PRIORITY_HIGH = PRIORITY_HIGH
    PRIORITY_NORMAL = PRIORITY_NORMAL
    PRIORITY_LOW = PRIORITY_LOW

    def __init__(
        self,
        max_concurrent: int = 2,
        min_interval: Optional[float] = None,
        jitter: Optional[float] = None,
        burst_limit: Optional[int] = None,
        recovery_quiet_period: float = 30.0,
    ):
        self._max_concurrent = max_concurrent
        self._semaphore = asyncio.Semaphore(max_concurrent)
        self._media_group_semaphore = asyncio.Semaphore(1)
        self.media_gate = TelegramMediaGate()

        # 1. Pacing configuration with environment fallback and safety bounds
        if min_interval is None:
            env_val = os.environ.get("TELEGRAM_MIN_REQUEST_INTERVAL")
            if env_val is not None:
                try:
                    self._baseline_interval = float(env_val)
                except (ValueError, TypeError):
                    self._baseline_interval = 1.0
            else:
                self._baseline_interval = 1.0
        else:
            self._baseline_interval = float(min_interval)

        if jitter is None:
            env_val = os.environ.get("TELEGRAM_REQUEST_JITTER")
            if env_val is not None:
                try:
                    self._jitter = float(env_val)
                except (ValueError, TypeError):
                    self._jitter = 0.2
            else:
                self._jitter = 0.2
        else:
            self._jitter = float(jitter)

        if burst_limit is None:
            env_val = os.environ.get("TELEGRAM_CONTROL_BURST_LIMIT")
            if env_val is not None:
                try:
                    self._burst_limit = int(env_val)
                except (ValueError, TypeError):
                    self._burst_limit = 1
            else:
                self._burst_limit = 1
        else:
            self._burst_limit = int(burst_limit)

        self._baseline_interval = max(0.0, min(30.0, self._baseline_interval))
        self._jitter = max(0.0, min(5.0, self._jitter))
        self._burst_limit = max(1, min(10, self._burst_limit))

        self._current_interval = self._baseline_interval
        self._recovery_quiet_period = recovery_quiet_period

        # 2. Pacer state
        self._pacer_lock = asyncio.Lock()
        self._next_allowed_time = 0.0
        self._last_request_time = 0.0
        self._last_flood_time = 0.0
        self._flood_count = 0

        # 3. FloodWait tracking state
        self._flood_wait_until = 0.0
        self._method_flood_until: Dict[str, float] = {}
        self._message_flood_until: Dict[Tuple[int, int], float] = {}
        self._flood_lock = asyncio.Lock()

        # 4. Entity and message caches
        self._user_cache: Dict[int, Tuple[float, Any]] = {}
        self._me_cache: Dict[str, Tuple[float, Any]] = {}
        self._message_states: Dict[Tuple[int, int], Dict[str, Any]] = {}

        # 5. Logging throttles
        self._last_flood_log_time = 0.0
        self._last_skip_log_time = 0.0
        self._last_pause_log_time = 0.0
        self._max_flood_sleep = MAX_FLOOD_SLEEP
        self._max_cache_size = MAX_CACHE_SIZE

        # 6. Diagnostic metrics
        self._stats = {
            "total_requests": 0,
            "flood_waits_recorded": 0,
            "throttled_requests": 0,
            "coalesced_edits": 0,
            "user_cache_hits": 0,
            "me_cache_hits": 0,
            "paced_requests": 0,
        }

    def configure(
        self,
        min_interval: Optional[float] = None,
        jitter: Optional[float] = None,
        burst_limit: Optional[int] = None,
        recovery_quiet_period: Optional[float] = None,
        download_concurrency: Optional[int] = None,
        upload_concurrency: Optional[int] = None,
        getfile_concurrency: Optional[int] = None,
        getfile_min_interval: Optional[float] = None,
    ):
        """Dynamically reconfigures pacing and media concurrency parameters."""
        if min_interval is not None:
            self._baseline_interval = max(0.0, min(30.0, float(min_interval)))
            self._current_interval = self._baseline_interval
        if jitter is not None:
            self._jitter = max(0.0, min(5.0, float(jitter)))
        if burst_limit is not None:
            self._burst_limit = max(1, min(10, int(burst_limit)))
        if recovery_quiet_period is not None:
            self._recovery_quiet_period = max(1.0, float(recovery_quiet_period))
        if any(x is not None for x in (download_concurrency, upload_concurrency, getfile_concurrency, getfile_min_interval)):
            self.media_gate.configure(
                download_concurrency=download_concurrency,
                upload_concurrency=upload_concurrency,
                getfile_concurrency=getfile_concurrency,
                getfile_min_interval=getfile_min_interval,
            )

    @asynccontextmanager
    async def media_download_slot(self):
        """Context manager to acquire a bounded Telegram media download slot."""
        async with self.media_gate.download_slot():
            yield

    @asynccontextmanager
    async def media_upload_slot(self):
        """Context manager to acquire a bounded Telegram media upload slot."""
        async with self.media_gate.upload_slot():
            yield

    @asynccontextmanager
    async def media_getfile_slot(self):
        """Context manager to acquire a bounded Telegram media GetFile slot."""
        async with self.media_gate.getfile_slot():
            yield

    async def execute_media_download(self, func: Callable, *args: Any, **kwargs: Any) -> Any:
        return await self.media_gate.execute_download(func, *args, **kwargs)

    async def execute_media_upload(self, func: Callable, *args: Any, **kwargs: Any) -> Any:
        return await self.media_gate.execute_upload(func, *args, **kwargs)

    def get_stats(self) -> Dict[str, Any]:
        """Returns diagnostic metrics for Telegram API traffic."""
        return dict(self._stats)

    def get_health_status(self) -> Dict[str, Any]:
        """Returns runtime health metrics for monitoring and liveness checks."""
        now = time.time()
        return {
            "global_flood_wait_remaining": max(0.0, self._flood_wait_until - now),
            "edit_flood_wait_remaining": max(0.0, self._method_flood_until.get("edit", 0.0) - now),
            "active_callers": self._max_concurrent - self._semaphore._value,
            "current_interval": self._current_interval,
            "baseline_interval": self._baseline_interval,
            "stats": dict(self._stats),
        }

    def reset(self):
        """Reset internal floodwait cooldowns, message states, pacer, and entity caches."""
        self._flood_wait_until = 0.0
        self._method_flood_until.clear()
        self._message_flood_until.clear()
        self._user_cache.clear()
        self._me_cache.clear()
        self._message_states.clear()
        self._current_interval = self._baseline_interval
        self._flood_count = 0
        self._last_flood_time = 0.0
        self._next_allowed_time = 0.0
        self._last_request_time = 0.0
        self.media_gate.reset()

    def get_flood_wait_remaining(
        self,
        method: Optional[str] = None,
        chat_id: Optional[int] = None,
        msg_id: Optional[int] = None,
    ) -> float:
        """
        Returns the number of seconds remaining in active FloodWait cooldown.
        If a method category (e.g. 'edit') is provided, inspects scoped cooldowns.
        """
        now = time.time()
        global_rem = max(0.0, self._flood_wait_until - now)
        if method is None and chat_id is None and msg_id is None:
            return global_rem

        method_rem = 0.0
        if method:
            cat = _categorize_method(None, method)
            method_rem = max(0.0, self._method_flood_until.get(cat, 0.0) - now)

        msg_rem = 0.0
        c_id = _safe_int(chat_id)
        m_id = _safe_int(msg_id)
        if c_id is not None and m_id is not None:
            msg_rem = max(0.0, self._message_flood_until.get((c_id, m_id), 0.0) - now)
        elif c_id is not None:
            msg_rem = max(0.0, self._message_flood_until.get((c_id, 0), 0.0) - now)

        return max(global_rem, method_rem, msg_rem)

    def is_flooded(
        self,
        method: Optional[str] = None,
        chat_id: Optional[int] = None,
        msg_id: Optional[int] = None,
    ) -> bool:
        """Returns True if there is an active FloodWait cooldown for the given scope."""
        return self.get_flood_wait_remaining(method=method, chat_id=chat_id, msg_id=msg_id) > 0

    async def record_flood_wait(
        self,
        seconds: float,
        method: str = "unknown",
        chat_id: Optional[int] = None,
        msg_id: Optional[int] = None,
    ):
        """
        Record a FloodWait duration and coordinate scoped cooldown + adaptive backoff.
        Scoping rule: An edit FloodWait applies strictly to edit operations and specific
        messages, preventing it from halting unrelated commands or background workers.
        """
        if seconds <= 0:
            return
        self._stats["flood_waits_recorded"] += 1
        mono_now = time.monotonic()
        self._last_flood_time = mono_now
        self._flood_count += 1

        # Adaptive backoff escalation:
        # baseline -> 2.0x after 1st FloodWait -> 3.5x after 2nd -> up to 5x max (capped at 5.0s)
        if self._baseline_interval > 0:
            if self._flood_count == 1:
                new_interval = max(self._current_interval, min(self._baseline_interval * 2.0, 5.0))
            elif self._flood_count == 2:
                new_interval = max(self._current_interval, min(self._baseline_interval * 3.5, 5.0))
            else:
                new_interval = max(self._current_interval, min(self._baseline_interval * 5.0, 5.0))

            if new_interval > self._current_interval:
                old_interval = self._current_interval
                self._current_interval = new_interval
                LOGS.warning(
                    f"[TelegramPacer] adaptive backoff increased to {self._current_interval:.1f}s "
                    f"(flood_count={self._flood_count}, previous={old_interval:.1f}s)"
                )

        wall_now = time.time()
        target = wall_now + seconds
        cat = _categorize_method(None, method)
        c_id = _safe_int(chat_id)
        m_id = _safe_int(msg_id)

        async with self._flood_lock:
            if cat == "edit":
                if target > self._method_flood_until.get("edit", 0.0):
                    self._method_flood_until["edit"] = target
                if c_id is not None and m_id is not None:
                    if target > self._message_flood_until.get((c_id, m_id), 0.0):
                        self._message_flood_until[(c_id, m_id)] = target
            elif cat == "media_group":
                if target > self._method_flood_until.get("media_group", 0.0):
                    self._method_flood_until["media_group"] = target
            elif cat in ("send", "delete", "callback"):
                if target > self._method_flood_until.get(cat, 0.0):
                    self._method_flood_until[cat] = target
                if c_id is not None and cat == "send":
                    chat_key = (c_id, 0)
                    if target > self._message_flood_until.get(chat_key, 0.0):
                        self._message_flood_until[chat_key] = target
            else:
                if target > self._flood_wait_until:
                    self._flood_wait_until = target

            # Bound cache size
            if len(self._message_flood_until) > self._max_cache_size:
                self._message_flood_until = {k: v for k, v in self._message_flood_until.items() if v > wall_now}

            if wall_now - self._last_flood_log_time >= 5.0:
                self._last_flood_log_time = wall_now
                LOGS.warning(f"[TelegramPacer] FloodWait scoped to {cat}: {seconds:.0f}s (method={method})")

    async def _acquire_pacing_slot(
        self,
        priority: int = PRIORITY_NORMAL,
        max_wait: Optional[float] = None,
    ) -> bool:
        """
        Acquires a pacing slot for control-plane requests.
        Enforces minimum spacing, randomized jitter, priority handling, and backoff decay.
        Returns True if allowed to proceed, False if dropped due to staleness (PRIORITY_LOW).
        """
        if self._current_interval <= 0:
            return True

        now = time.monotonic()
        async with self._pacer_lock:
            # Check for adaptive backoff recovery after quiet period
            if self._flood_count > 0 and (now - self._last_flood_time > self._recovery_quiet_period):
                old_interval = self._current_interval
                self._current_interval = max(self._baseline_interval, self._current_interval * 0.7)
                if self._current_interval <= self._baseline_interval * 1.05:
                    self._current_interval = self._baseline_interval
                    self._flood_count = 0
                    LOGS.info(f"[TelegramPacer] recovered to baseline pacing ({self._baseline_interval:.2f}s)")
                else:
                    LOGS.info(
                        f"[TelegramPacer] adaptive backoff decaying: {old_interval:.2f}s -> {self._current_interval:.2f}s"
                    )

            effective_interval = self._current_interval
            if priority <= PRIORITY_HIGH:
                # High priority requests use reduced spacing to avoid unnecessary user lag
                effective_interval = min(effective_interval, max(0.2, self._baseline_interval * 0.5))

            # Apply small randomized jitter
            jitter_val = random.uniform(-self._jitter, self._jitter) if self._jitter > 0 else 0.0
            spacing = max(0.05, effective_interval + jitter_val)

            target_time = max(now, self._next_allowed_time)
            wait_needed = target_time - now

            # Stale low-priority drop check
            if priority >= PRIORITY_LOW:
                effective_max_wait = max_wait if max_wait is not None else 0.0
                if wait_needed > effective_max_wait:
                    self._stats["coalesced_edits"] += 1
                    return False

            # Reserve slot for next request race-safely
            self._next_allowed_time = target_time + spacing

        if wait_needed > 0:
            if wait_needed >= 0.05:
                LOGS.info(f"[TelegramPacer] control request delayed {wait_needed:.2f}s (priority={priority})")
            await asyncio.sleep(wait_needed)

        self._stats["paced_requests"] += 1
        return True

    async def wait_if_flooded(
        self,
        max_wait: Optional[float] = None,
        method: Optional[str] = None,
        chat_id: Optional[int] = None,
        msg_id: Optional[int] = None,
        priority: int = PRIORITY_NORMAL,
    ) -> bool:
        """
        Asynchronously wait if there is an active FloodWait cooldown.
        Rules:
        1. Low-priority operations (e.g. progress ticks) NEVER wait; returns False immediately.
        2. Sleeps exceeding MAX_FLOOD_SLEEP are forbidden; returns False immediately.
        3. If remaining cooldown exceeds max_wait, returns False immediately without sleeping.
        Returns True if cooldown is 0 or was waited out safely.
        """
        rem = self.get_flood_wait_remaining(method=method, chat_id=chat_id, msg_id=msg_id)
        if rem <= 0:
            return True

        if priority >= PRIORITY_LOW:
            return False

        effective_max = min(max_wait if max_wait is not None else float("inf"), self._max_flood_sleep)
        if rem > effective_max:
            return False

        now = time.time()
        if now - self._last_pause_log_time >= 15.0:
            self._last_pause_log_time = now
            LOGS.info(f"[telegram-gate] Pausing request for active FloodWait cooldown ({rem:.1f}s remaining)...")
        await asyncio.sleep(rem)
        return True

    async def execute(
        self,
        func: Callable[..., Any],
        *args: Any,
        max_retries: int = 3,
        max_wait: Optional[float] = None,
        raise_on_flood: bool = True,
        semaphore: Optional[asyncio.Semaphore] = None,
        priority: int = PRIORITY_NORMAL,
        chat_id: Optional[int] = None,
        msg_id: Optional[int] = None,
        **kwargs: Any,
    ) -> Any:
        """
        Execute a Telegram API callable through the concurrency semaphore, centralized pacer,
        and FloodWait gate.
        Automatically coordinates FloodWait responses and performs bounded retries.
        MEDIA PLANE calls (download_media, upload_file, etc.) bypass control-plane gating completely.
        """
        method_override = kwargs.pop("method", None)
        method_name = method_override or getattr(func, "__name__", str(func))
        cat = _categorize_method(func, method_name)

        # Media plane transfers: route through bounded media semaphores (never gated by control pacer)
        if cat == "media":
            method_lower = (method_name or getattr(func, "__name__", "")).lower()
            if any(k in method_lower for k in ["download", "get_file"]):
                return await self.media_gate.execute_download(func, *args, **kwargs)
            elif any(k in method_lower for k in ["upload", "reply_video", "reply_document", "save_file"]):
                return await self.media_gate.execute_upload(func, *args, **kwargs)
            else:
                pfunc = partial(func, *args, **kwargs)
                return await pfunc()

        if chat_id is None or msg_id is None:
            c_id, m_id = _resolve_target(func, args, kwargs)
            chat_id = chat_id if chat_id is not None else c_id
            msg_id = msg_id if msg_id is not None else m_id

        active_sem = semaphore or self._semaphore
        attempt = 0
        while attempt < max_retries:
            attempt += 1

            # 1. Pre-semaphore check: avoid queueing if FloodWait is active or excessive
            rem = self.get_flood_wait_remaining(method=cat, chat_id=chat_id, msg_id=msg_id)
            if rem > 0:
                if priority >= PRIORITY_LOW or (max_wait is not None and rem > max_wait) or rem > self._max_flood_sleep:
                    self._stats["throttled_requests"] += 1
                    if not raise_on_flood:
                        return None
                    _raise_flood_error(rem)
                    return None

                waited = await self.wait_if_flooded(
                    max_wait=max_wait, method=cat, chat_id=chat_id, msg_id=msg_id, priority=priority
                )
                if not waited:
                    self._stats["throttled_requests"] += 1
                    if not raise_on_flood:
                        return None
                    _raise_flood_error(rem)
                    return None

            try:
                self._stats["total_requests"] += 1
                async with active_sem:
                    # 2. In-semaphore check: another caller ahead of us may have hit FloodWait
                    rem = self.get_flood_wait_remaining(method=cat, chat_id=chat_id, msg_id=msg_id)
                    if rem > 0:
                        if priority >= PRIORITY_LOW or (max_wait is not None and rem > max_wait) or rem > self._max_flood_sleep:
                            self._stats["throttled_requests"] += 1
                            if not raise_on_flood:
                                return None
                            _raise_flood_error(rem)
                            return None

                        waited = await self.wait_if_flooded(
                            max_wait=max_wait, method=cat, chat_id=chat_id, msg_id=msg_id, priority=priority
                        )
                        if not waited:
                            self._stats["throttled_requests"] += 1
                            if not raise_on_flood:
                                return None
                            _raise_flood_error(rem)
                            return None

                    # 3. Control-Plane Request Pacing
                    allowed = await self._acquire_pacing_slot(priority=priority, max_wait=max_wait)
                    if not allowed:
                        self._stats["throttled_requests"] += 1
                        if not raise_on_flood:
                            return None
                        return None

                    pfunc = partial(func, *args, **kwargs)
                    try:
                        res = await pfunc()
                        self._last_request_time = time.monotonic()
                        return res
                    finally:
                        self._last_request_time = time.monotonic()

            except Exception as e:
                # 1. Pyrogram / wzgram FloodWait
                if pyro_errors and isinstance(e, pyro_errors.FloodWait):
                    wait_sec = float(e.value)
                    await self.record_flood_wait(wait_sec, method=method_name, chat_id=chat_id, msg_id=msg_id)
                    if not raise_on_flood:
                        return None
                    if (max_wait is not None and wait_sec > max_wait) or wait_sec > self._max_flood_sleep:
                        raise
                    if attempt < max_retries:
                        await asyncio.sleep(min(wait_sec, self._max_flood_sleep))
                        continue
                    raise

                # 2. Telethon FloodWaitError
                if tele_errors and isinstance(e, tele_errors.FloodWaitError):
                    wait_sec = float(e.seconds)
                    await self.record_flood_wait(wait_sec, method=method_name, chat_id=chat_id, msg_id=msg_id)
                    if not raise_on_flood:
                        return None
                    if (max_wait is not None and wait_sec > max_wait) or wait_sec > self._max_flood_sleep:
                        raise
                    if attempt < max_retries:
                        await asyncio.sleep(min(wait_sec, self._max_flood_sleep))
                        continue
                    raise

                # 3. Transient BadRequest / MessageNotModified
                if pyro_errors and (
                    (hasattr(pyro_errors, "MessageNotModified") and isinstance(e, pyro_errors.MessageNotModified))
                    or (isinstance(e, pyro_errors.BadRequest) and "MESSAGE_NOT_MODIFIED" in str(e).upper())
                ):
                    return None

                if tele_errors and isinstance(e, tele_errors.rpcerrorlist.MessageNotModifiedError):
                    return None

                # For all other exceptions, re-raise
                raise

        return None

    async def execute_media_group(
        self,
        func: Callable[..., Any],
        *args: Any,
        chat_id: Optional[int] = None,
        max_retries: int = 3,
        max_wait: Optional[float] = None,
        raise_on_flood: bool = True,
        priority: int = PRIORITY_NORMAL,
        **kwargs: Any,
    ) -> Any:
        """
        Execute media group (album) uploads through a dedicated media-group gate.
        Protects against FloodWait and rate-limits concurrent album uploads without
        occupying or blocking the small control-plane semaphore slots.
        """
        call_kwargs = dict(kwargs)
        if chat_id is not None and not args:
            call_kwargs["chat_id"] = chat_id
        return await self.execute(
            func,
            *args,
            chat_id=chat_id,
            max_retries=max_retries,
            max_wait=max_wait,
            raise_on_flood=raise_on_flood,
            semaphore=self._media_group_semaphore,
            priority=priority,
            method="media_group",
            **call_kwargs,
        )

    async def safe_edit_message(
        self,
        message: Any,
        text: str,
        buttons: Any = None,
        min_interval: float = 1.0,
        force: bool = False,
        priority: int = PRIORITY_NORMAL,
        max_wait: float = 3.0,
        raise_on_flood: bool = False,
        **kwargs: Any,
    ) -> Optional[Any]:
        """
        Safely edit a Telegram message with per-message spacing, deduplication, and coalescing.
        Guarantees that redundant edits are skipped and edits to the same message observe min_interval.
        """
        if not message or not hasattr(message, "edit"):
            return None

        chat_id = getattr(message, "chat_id", None) or getattr(getattr(message, "chat", None), "id", None)
        msg_id = getattr(message, "id", None) or getattr(message, "message_id", None)
        c_id = _safe_int(chat_id)
        m_id = _safe_int(msg_id)
        key = (c_id, m_id) if (c_id is not None and m_id is not None) else None

        now = time.time()
        if key:
            if key not in self._message_states:
                self._message_states[key] = {
                    "last_edit_time": 0.0,
                    "last_text": None,
                    "last_buttons": None,
                    "lock": asyncio.Lock(),
                }
            state = self._message_states[key]

            async with state["lock"]:
                # Content deduplication check
                if not force and state["last_text"] == text and state["last_buttons"] == buttons:
                    self._stats["coalesced_edits"] += 1
                    return message

                # Minimum spacing check
                if not force and (now - state["last_edit_time"] < min_interval):
                    self._stats["coalesced_edits"] += 1
                    if priority >= PRIORITY_LOW:
                        return None

                edit_kwargs = dict(kwargs)
                if buttons is not None:
                    edit_kwargs["buttons"] = buttons

                res = await self.execute(
                    message.edit,
                    text,
                    max_retries=1,
                    max_wait=max_wait,
                    raise_on_flood=raise_on_flood,
                    priority=priority,
                    chat_id=chat_id,
                    msg_id=msg_id,
                    **edit_kwargs,
                )
                if res is not None:
                    state["last_edit_time"] = time.time()
                    state["last_text"] = text
                    state["last_buttons"] = buttons
                    return res
                return None
        else:
            edit_kwargs = dict(kwargs)
            if buttons is not None:
                edit_kwargs["buttons"] = buttons
            return await self.execute(
                message.edit,
                text,
                max_retries=1,
                max_wait=max_wait,
                raise_on_flood=raise_on_flood,
                priority=priority,
                **edit_kwargs,
            )

    async def send_status_message(
        self,
        chat_id: int,
        message: Any = None,
        text: str = "`Download Pending…`",
        max_wait: float = 5.0,
    ) -> Optional[Any]:
        """
        Safely sends an optional status message without triggering FloodWait storms.
        If an active FloodWait cooldown exists or is encountered, records it and skips
        the status notification rather than crashing or stalling the media job.
        NEVER triggers an immediate fallback RPC upon FloodWait or failure.
        """
        # 1. Check if send FloodWait is active
        rem = self.get_flood_wait_remaining(method="send", chat_id=chat_id)
        if rem > 0:
            now = time.time()
            if now - self._last_skip_log_time >= 10.0:
                self._last_skip_log_time = now
                LOGS.info(f"[telegram-gate] Skipping status message ('{text[:30]}') due to active FloodWait ({rem:.1f}s remaining)")
            return None

        # 2. Attempt reply if message object is available
        if message and hasattr(message, "reply"):
            try:
                return await self.execute(
                    message.reply,
                    text,
                    quote=True,
                    max_retries=1,
                    max_wait=max_wait,
                    raise_on_flood=False,
                    priority=PRIORITY_NORMAL,
                    chat_id=chat_id,
                )
            except Exception:
                return None

        # 3. Fallback to pyro.send_message ONLY if there is no message to reply to
        if not message:
            try:
                from bot import pyro
                return await self.execute(
                    pyro.send_message,
                    chat_id,
                    text,
                    max_retries=1,
                    max_wait=max_wait,
                    raise_on_flood=False,
                    priority=PRIORITY_NORMAL,
                    chat_id=chat_id,
                )
            except Exception:
                return None

        return None

    async def get_cached_user(self, client: Any, user_id: int, ttl: float = 300.0) -> Any:
        """Retrieve user entity with TTL caching to avoid duplicate get_users calls."""
        now = time.time()
        if user_id in self._user_cache:
            ts, user_obj = self._user_cache[user_id]
            if now - ts < ttl:
                self._stats["user_cache_hits"] += 1
                return user_obj

        if len(self._user_cache) > self._max_cache_size:
            self._user_cache.clear()

        try:
            user = await self.execute(client.get_users, user_id, priority=PRIORITY_HIGH)
            if user:
                self._user_cache[user_id] = (now, user)
            return user
        except Exception:
            return None

    async def get_cached_me(self, client: Any, client_key: str = "tele", ttl: float = 600.0) -> Any:
        """Retrieve bot self entity with TTL caching to avoid polling get_me repeatedly."""
        now = time.time()
        if client_key in self._me_cache:
            ts, me_obj = self._me_cache[client_key]
            if now - ts < ttl:
                self._stats["me_cache_hits"] += 1
                return me_obj

        if len(self._me_cache) > self._max_cache_size:
            self._me_cache.clear()

        try:
            me = await self.execute(client.get_me, priority=PRIORITY_HIGH)
            if me:
                self._me_cache[client_key] = (now, me)
            return me
        except Exception:
            return None


# Global Telegram gate singleton
tg_gate = TelegramGate(max_concurrent=2)
tg_media_gate = tg_gate.media_gate
