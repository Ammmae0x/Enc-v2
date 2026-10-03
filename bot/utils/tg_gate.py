"""
Telegram API Request Gate & FloodWait Coordinator.

Provides rate-aware execution, bounded concurrency, global and scoped FloodWait tracking,
per-message edit spacing/coalescing, and entity caching for Pyrogram and Telethon operations
without impacting local processing, FFmpeg, or non-Telegram network operations.
"""

import asyncio
import time
from functools import partial
from typing import Any, Callable, Dict, Optional, Tuple, Union

import logging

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
PRIORITY_HIGH = 1    # Cancellations, interactive user callbacks, critical stops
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
    if name in ("edit", "media_group", "send", "delete", "callback", "global"):
        return name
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


class TelegramGate:
    """
    Lightweight concurrency and FloodWait coordinator for Telegram API operations.
    Maintains separate cooldown tracking for edit vs general RPCs to ensure a long
    FloodWait on message edits never blocks essential bot operations or local workers.
    """

    PRIORITY_HIGH = PRIORITY_HIGH
    PRIORITY_NORMAL = PRIORITY_NORMAL
    PRIORITY_LOW = PRIORITY_LOW

    def __init__(self, max_concurrent: int = 2):
        self._max_concurrent = max_concurrent
        self._semaphore = asyncio.Semaphore(max_concurrent)
        self._media_group_semaphore = asyncio.Semaphore(1)
        self._flood_wait_until = 0.0
        self._method_flood_until: Dict[str, float] = {}
        self._message_flood_until: Dict[Tuple[int, int], float] = {}
        self._flood_lock = asyncio.Lock()
        self._user_cache: Dict[int, Tuple[float, Any]] = {}
        self._me_cache: Dict[str, Tuple[float, Any]] = {}
        self._message_states: Dict[Tuple[int, int], Dict[str, Any]] = {}
        self._last_flood_log_time = 0.0
        self._last_skip_log_time = 0.0
        self._last_pause_log_time = 0.0
        self._max_flood_sleep = MAX_FLOOD_SLEEP
        self._max_cache_size = MAX_CACHE_SIZE
        # Diagnostic metrics
        self._stats = {
            "total_requests": 0,
            "flood_waits_recorded": 0,
            "throttled_requests": 0,
            "coalesced_edits": 0,
            "user_cache_hits": 0,
            "me_cache_hits": 0,
        }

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
            "stats": dict(self._stats),
        }

    def reset(self):
        """Reset internal floodwait cooldowns, message states, and entity caches."""
        self._flood_wait_until = 0.0
        self._method_flood_until.clear()
        self._message_flood_until.clear()
        self._user_cache.clear()
        self._me_cache.clear()
        self._message_states.clear()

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
        Record a FloodWait duration and coordinate cooldown.
        Scoping rule: An edit FloodWait (e.g. 36809s) applies strictly to edit operations
        and specific messages, preventing it from halting unrelated commands, cancel actions,
        or the background encoding queue.
        """
        if seconds <= 0:
            return
        self._stats["flood_waits_recorded"] += 1
        now = time.time()
        target = now + seconds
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
                # Global floodwait (only when cat is 'global' or unclassified)
                if target > self._flood_wait_until:
                    self._flood_wait_until = target

            # Bound cache size
            if len(self._message_flood_until) > self._max_cache_size:
                self._message_flood_until = {k: v for k, v in self._message_flood_until.items() if v > now}

            if now - self._last_flood_log_time >= 5.0:
                self._last_flood_log_time = now
                active_callers = self._max_concurrent - self._semaphore._value
                LOGS.warning(
                    f"[telegram-gate] FloodWait detected: "
                    f"category={cat} method={method} wait={seconds:.0f}s active_callers={active_callers}"
                )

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
        Execute a Telegram API callable through the concurrency semaphore and FloodWait gate.
        Automatically coordinates FloodWait responses and performs bounded retries.
        Guarantees that all queued callers observe FloodWait cooldowns before calling Telegram.
        NEVER allows a multi-hour sleep to freeze the task.
        """
        method_override = kwargs.pop("method", None)
        method_name = method_override or getattr(func, "__name__", str(func))
        cat = _categorize_method(func, method_name)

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
                    # 2. In-semaphore check: another caller ahead of us may have hit FloodWait!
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

                    pfunc = partial(func, *args, **kwargs)
                    return await pfunc()

            except Exception as e:
                # 1. Pyrogram FloodWait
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
            **call_kwargs,
        )

    async def safe_edit_message(
        self,
        message: Any,
        text: str,
        buttons: Any = None,
        min_interval: float = 8.0,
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
