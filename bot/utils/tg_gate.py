"""
Telegram API Request Gate & FloodWait Coordinator.

Provides rate-aware execution, bounded concurrency, global FloodWait tracking,
and entity caching for Pyrogram and Telethon operations without impacting
local processing, FFmpeg, or non-Telegram network operations.
"""

import asyncio
import time
from functools import partial
from typing import Any, Callable, Dict, Optional, Tuple

try:
    from pyrogram import errors as pyro_errors
except ImportError:
    pyro_errors = None

try:
    from telethon import errors as tele_errors
except ImportError:
    tele_errors = None

from bot.utils.log_utils import log, logger


class TelegramGate:
    """
    Lightweight concurrency and FloodWait coordinator for Telegram API operations.
    """

    def __init__(self, max_concurrent: int = 8):
        self._max_concurrent = max_concurrent
        self._semaphore = asyncio.Semaphore(max_concurrent)
        self._flood_wait_until = 0.0
        self._flood_lock = asyncio.Lock()
        self._user_cache: Dict[int, Tuple[float, Any]] = {}
        self._me_cache: Dict[str, Tuple[float, Any]] = {}
        self._last_flood_log_time = 0.0
        # Diagnostic metrics
        self._stats = {
            "total_requests": 0,
            "flood_waits_recorded": 0,
            "user_cache_hits": 0,
            "me_cache_hits": 0,
        }

    def get_stats(self) -> Dict[str, Any]:
        """Returns diagnostic metrics for Telegram API traffic."""
        return dict(self._stats)

    def get_flood_wait_remaining(self) -> float:
        """Returns the number of seconds remaining in active FloodWait cooldown."""
        rem = self._flood_wait_until - time.time()
        return max(0.0, rem)

    def is_flooded(self) -> bool:
        """Returns True if there is an active FloodWait cooldown."""
        return self.get_flood_wait_remaining() > 0

    async def record_flood_wait(self, seconds: float, method: str = "unknown"):
        """Record a FloodWait duration and coordinate cooldown across all workers."""
        if seconds <= 0:
            return
        self._stats["flood_waits_recorded"] += 1
        now = time.time()
        async with self._flood_lock:
            target = now + seconds
            if target > self._flood_wait_until:
                self._flood_wait_until = target
                if now - self._last_flood_log_time >= 5.0 or (target - self._flood_wait_until) > 10.0:
                    self._last_flood_log_time = now
                    active_callers = self._max_concurrent - self._semaphore._value
                    log(
                        f"[telegram-gate] FloodWait detected: "
                        f"method={method} wait={seconds:.0f}s active_callers={active_callers}"
                    )

    async def wait_if_flooded(self, max_wait: Optional[float] = None) -> bool:
        """
        Asynchronously wait if there is an active FloodWait cooldown.
        If max_wait is provided and remaining cooldown exceeds max_wait, returns False
        immediately without sleeping (allowing callers to skip optional operations).
        Returns True if cooldown is 0 or was waited out.
        """
        rem = self.get_flood_wait_remaining()
        if rem > 0:
            if max_wait is not None and rem > max_wait:
                return False
            now = time.time()
            if now - self._last_flood_log_time >= 10.0:
                self._last_flood_log_time = now
                log(f"[telegram-gate] Pausing request for active FloodWait cooldown ({rem:.1f}s remaining)...")
            await asyncio.sleep(rem)
        return True

    async def execute(
        self,
        func: Callable[..., Any],
        *args: Any,
        max_retries: int = 3,
        max_wait: Optional[float] = None,
        raise_on_flood: bool = True,
        **kwargs: Any,
    ) -> Any:
        """
        Execute a Telegram API callable through the concurrency semaphore and FloodWait gate.
        Automatically coordinates FloodWait responses and performs bounded retries.
        """
        method_name = getattr(func, "__name__", str(func))
        attempt = 0
        while attempt < max_retries:
            attempt += 1
            can_proceed = await self.wait_if_flooded(max_wait=max_wait)
            if not can_proceed:
                rem = self.get_flood_wait_remaining()
                if not raise_on_flood:
                    return None
                if pyro_errors:
                    err = pyro_errors.FloodWait(value=int(rem))
                    err.value = rem
                    raise err
                elif tele_errors:
                    raise tele_errors.FloodWaitError(request=None, capture=int(rem))
                return None

            try:
                self._stats["total_requests"] += 1
                async with self._semaphore:
                    pfunc = partial(func, *args, **kwargs)
                    return await pfunc()

            except Exception as e:
                # 1. Pyrogram FloodWait
                if pyro_errors and isinstance(e, pyro_errors.FloodWait):
                    wait_sec = float(e.value)
                    await self.record_flood_wait(wait_sec, method=method_name)
                    if max_wait is not None and wait_sec > max_wait:
                        if not raise_on_flood:
                            return None
                        raise
                    if attempt < max_retries:
                        await asyncio.sleep(wait_sec)
                        continue
                    raise

                # 2. Telethon FloodWaitError
                if tele_errors and isinstance(e, tele_errors.FloodWaitError):
                    wait_sec = float(e.seconds)
                    await self.record_flood_wait(wait_sec, method=method_name)
                    if max_wait is not None and wait_sec > max_wait:
                        if not raise_on_flood:
                            return None
                        raise
                    if attempt < max_retries:
                        await asyncio.sleep(wait_sec)
                        continue
                    raise

                # 3. Transient BadRequest / MessageNotModified (safe to ignore or log)
                if pyro_errors and isinstance(e, pyro_errors.BadRequest):
                    # If message was not modified, don't treat as failure
                    if "MESSAGE_NOT_MODIFIED" in str(e):
                        return None
                    raise

                if tele_errors and isinstance(e, tele_errors.rpcerrorlist.MessageNotModifiedError):
                    return None

                # For all other exceptions, re-raise
                raise

        return None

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
        NEVER triggers an immediate fallback RPC upon FloodWait.
        """
        # 1. Check if global FloodWait is active
        rem = self.get_flood_wait_remaining()
        if rem > 0:
            log(f"[telegram-gate] Skipping status message ('{text[:30]}') due to active FloodWait ({rem:.1f}s remaining)")
            return None

        # 2. Attempt reply if message object is available
        if message and hasattr(message, "reply"):
            try:
                res = await self.execute(
                    message.reply,
                    text,
                    quote=True,
                    max_retries=1,
                    max_wait=max_wait,
                    raise_on_flood=False,
                )
                if res:
                    return res
            except Exception as e:
                if (pyro_errors and isinstance(e, pyro_errors.FloodWait)) or (tele_errors and isinstance(e, tele_errors.FloodWaitError)):
                    return None

        # 3. If no message or reply failed due to non-FloodWait reason, check FloodWait again before fallback
        if self.get_flood_wait_remaining() > 0:
            return None

        # 4. Fallback to pyro.send_message
        try:
            from bot import pyro
            return await self.execute(
                pyro.send_message,
                chat_id,
                text,
                max_retries=1,
                max_wait=max_wait,
                raise_on_flood=False,
            )
        except Exception:
            return None

    async def get_cached_user(self, client: Any, user_id: int, ttl: float = 300.0) -> Any:
        """Retrieve user entity with TTL caching to avoid duplicate get_users calls."""
        now = time.time()
        if user_id in self._user_cache:
            ts, user_obj = self._user_cache[user_id]
            if now - ts < ttl:
                self._stats["user_cache_hits"] += 1
                return user_obj

        try:
            user = await self.execute(client.get_users, user_id)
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

        try:
            me = await self.execute(client.get_me)
            if me:
                self._me_cache[client_key] = (now, me)
            return me
        except Exception:
            return None


# Global Telegram gate singleton
tg_gate = TelegramGate(max_concurrent=8)
