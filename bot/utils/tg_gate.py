"""
Telegram API Request Gate & FloodWait Coordinator.

Provides rate-aware execution, bounded concurrency, centralized control-plane request pacing,
adaptive FloodWait backoff, global and scoped FloodWait tracking, per-message edit spacing/coalescing,
and entity caching for Pyrogram/wzgram and Telethon operations without impacting local processing,
FFmpeg, or MTProto media transfers.
"""

import asyncio
import contextvars
import inspect
import logging
import os
import random
import re
import time
from collections import deque
from collections.abc import Callable
from contextlib import asynccontextmanager
from functools import partial
from typing import Any

try:
    from pyrogram import errors as pyro_errors
except ImportError:
    pyro_errors = None

from bot.utils.pyro_compat import errors as tele_errors

LOGS = logging.getLogger(__name__)

# Canonical Request Priority Hierarchy
PRIORITY_CRITICAL = 0
PRIORITY_P0_CRITICAL = 0   # FloodWait recovery, cancellation notifications, shutdown, fatal errors
PRIORITY_IMPORTANT = 1
PRIORITY_P1_IMPORTANT = 1  # Job start/completion announcements, upload/download finished, user commands
PRIORITY_HIGH = 1          # Backward compatibility alias for P1
PRIORITY_NORMAL = 2
PRIORITY_P2_NORMAL = 2     # Standard informational messages, queue listings
PRIORITY_PROGRESS = 3
PRIORITY_P3_PROGRESS = 3   # Periodic progress edits, background status updates
PRIORITY_LOW = 3           # Backward compatibility alias for P3


def _maybe_inject_chat_id_kwarg(
    func: Any,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    chat_id: int | None,
) -> dict[str, Any]:
    """Forward `chat_id` into `kwargs` only when `func` accepts it safely.

    `TelegramGate.execute()` uses `chat_id=` for scoping/pacing metadata, which
    would otherwise swallow `func(..., chat_id=...)` calls (`Message.copy`,
    `Client.send_photo`, etc.). Inspecting the callable signature preserves both
    callers passing `chat_id` to `func` and callers/mocks with 0-arg or
    Telethon signatures where `chat_id` is not an accepted parameter.
    """
    if chat_id is None or func is None or "chat_id" in kwargs:
        return kwargs
    try:
        sig = inspect.signature(func)
    except (ValueError, TypeError):
        return kwargs

    param = sig.parameters.get("chat_id")
    if param is None:
        return kwargs

    if param.kind == inspect.Parameter.KEYWORD_ONLY:
        out = dict(kwargs)
        out["chat_id"] = chat_id
        return out

    if param.kind == inspect.Parameter.POSITIONAL_OR_KEYWORD:
        positional_index = 0
        for name, p in sig.parameters.items():
            if name == "chat_id":
                break
            if p.kind in (
                inspect.Parameter.POSITIONAL_ONLY,
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
            ):
                positional_index += 1
        if len(args) <= positional_index:
            out = dict(kwargs)
            out["chat_id"] = chat_id
            return out

    return kwargs


def _extract_percentage(text: str | None) -> float | None:
    """Extract numeric percentage from formatted progress text if present."""
    if not text:
        return None
    m = re.search(r"(\d+(?:\.\d+)?)\s*%", text)
    if m:
        try:
            return float(m.group(1))
        except (ValueError, TypeError):
            return None
    return None


def _normalize_text(text: str | None) -> str:
    """Normalize message text by stripping markdown formatting and collapsing whitespace."""
    if not text:
        return ""
    cleaned = re.sub(r"[`*_~]", "", text)
    return " ".join(cleaned.split())

# Maximum time (in seconds) the gate is permitted to sleep on FloodWait.
# Any FloodWait exceeding this value is NEVER waited out in an async sleep;
# it is immediately skipped (or raised) to prevent freezing event loops or tasks for hours.
MAX_FLOOD_SLEEP = 30.0

# FloodWait Storm Auto-Quiet Cushion (#19):
# >= 5 control-plane FloodWaits within 600s activates a 900s low-chatter cushion (>= 60s progress edit cadence)
FLOOD_STORM_THRESHOLD = 5
FLOOD_STORM_WINDOW_S = 600.0
FLOOD_STORM_CUSHION_S = 900.0
FLOOD_STORM_EDIT_MIN_INTERVAL = 60.0

# Memory bounds for entity and message tracking caches
MAX_CACHE_SIZE = 500


def _categorize_method(func: Any, method_name: str | None = None) -> str:
    """Categorize a Telegram API method into a functional rate-limiting scope."""
    if not method_name or not isinstance(method_name, str):
        raw = getattr(func, "__name__", None) if func is not None else None
        if not isinstance(raw, str):
            raw = getattr(func, "_mock_name", None) or str(func or "")
        method_name = str(raw)
    name = str(method_name or "").lower()
    if name in ("edit", "media_group", "send", "delete", "callback", "global", "media"):
        return name
    if "send_media_group" in name:
        return "media_group"
    # Media plane operations must never be gated by control-plane locks
    if any(
        k in name
        for k in [
            "download_media",
            "upload_media",
            "upload_file",
            "reply_video",
            "reply_document",
            "reply_photo",
            "reply_audio",
            "send_document",
            "send_video",
            "send_file",
            "send_photo",
            "send_audio",
            "send_media",
            "save_file",
            "get_file",
        ]
    ):
        return "media"
    if any(k in name for k in ["edit_text", "edit_caption", "edit_reply_markup", "edit_message", "edit"]):
        return "edit"
    if any(k in name for k in ["send_message", "send", "reply", "respond", "forward", "copy"]):
        return "send"
    if any(k in name for k in ["delete", "delete_messages"]):
        return "delete"
    if any(k in name for k in ["answer", "answer_callback_query", "callback"]):
        return "callback"
    return "global"


def _safe_int(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    if hasattr(val, "_mock_name") or hasattr(val, "_spec_class"):
        return None
    try:
        res = int(val)
        return res if res != 0 else None
    except (ValueError, TypeError):
        return None


def _has_real_attr(obj: Any, name: str) -> bool:
    """Return True if obj defines attribute statically or in instance dict (ignores dynamic MagicMock attrs)."""
    if obj is None:
        return False
    if hasattr(type(obj), name):
        return True
    try:
        inst_dict = object.__getattribute__(obj, "__dict__")
    except AttributeError:
        return hasattr(obj, name)
    if name in inst_dict:
        return True
    if "_mock_methods" in inst_dict:
        return name in (inst_dict["_mock_methods"] or ())
    return hasattr(obj, name)


def _is_callback_query(obj: Any) -> bool:
    """Return True when obj represents a Pyrogram, wzgram, or Telethon CallbackQuery."""
    if obj is None:
        return False
    mod = getattr(type(obj), "__module__", "")
    mod_lower = mod.lower() if isinstance(mod, str) else ""
    cls_name = getattr(type(obj), "__name__", "")
    if "telethon.events.callbackquery" in mod_lower:
        return True
    if "telethon.events.newmessage" in mod_lower:
        return False
    if ("pyrogram" in mod_lower or "wzgram" in mod_lower) and cls_name == "CallbackQuery":
        return True
    if ("pyrogram" in mod_lower or "wzgram" in mod_lower) and cls_name == "Message":
        return False
    try:
        inst_dict = object.__getattribute__(obj, "__dict__")
    except AttributeError:
        inst_dict = {}
    spec_cls = inst_dict.get("_spec_class")
    if spec_cls is not None:
        spec_mod = getattr(spec_cls, "__module__", "") or ""
        spec_name = getattr(spec_cls, "__name__", "")
        if spec_name == "CallbackQuery" and any(k in spec_mod.lower() for k in ("pyrogram", "wzgram", "telethon")):
            return True
        if spec_name == "Message":
            return False

    if _has_real_attr(obj, "edit_message_text") or _has_real_attr(obj, "chat_instance"):
        return True
    if _has_real_attr(obj, "data") and any(
        _has_real_attr(obj, k) for k in ("answer", "from_user", "query", "message", "message_id")
    ):
        return True
    if _has_real_attr(obj, "query") and _has_real_attr(obj, "answer"):
        return True
    if _has_real_attr(obj, "answer") and _has_real_attr(obj, "message"):
        try:
            inner = getattr(obj, "message", None)
        except AttributeError:
            inner = None
        if inner is not None and not isinstance(inner, (str, bytes)) and not (
            (hasattr(inner, "_mock_name") or hasattr(inner, "_spec_class"))
            and not _has_real_attr(inner, "id")
            and not _has_real_attr(inner, "chat")
        ):
            return True
    return False


def _extract_inner_message(obj: Any) -> Any:
    """Return nested CallbackQuery.message when present and non-scalar (never Telethon str .message)."""
    if obj is None or not _has_real_attr(obj, "message"):
        return None
    try:
        inner = getattr(obj, "message", None)
    except AttributeError:
        return None
    if inner is None or isinstance(inner, (str, bytes)) or inner is obj:
        return None
    if (hasattr(inner, "_mock_name") or hasattr(inner, "_spec_class")) and not any(
        _has_real_attr(inner, k) for k in ("chat", "chat_id", "id", "message_id", "edit", "edit_text")
    ):
        return None
    return inner


def _extract_target_key_ids(obj: Any) -> tuple[int | None, int | None]:
    """Extract canonical (chat_id, message_id) from a Message or CallbackQuery without confusing query_id for msg_id."""
    if obj is None:
        return None, None

    inner = _extract_inner_message(obj)
    is_cb = _is_callback_query(obj)
    chat_id = None
    msg_id = None

    if inner is not None:
        chat_obj = getattr(inner, "chat", None)
        chat_id = (
            _safe_int(getattr(chat_obj, "id", None))
            or _safe_int(chat_obj)
            or _safe_int(getattr(inner, "chat_id", None))
        )
        msg_id = _safe_int(getattr(inner, "message_id", None)) or _safe_int(getattr(inner, "id", None))

    if chat_id is None:
        chat_obj = getattr(obj, "chat", None)
        chat_id = (
            _safe_int(getattr(chat_obj, "id", None))
            or _safe_int(chat_obj)
            or _safe_int(getattr(obj, "chat_id", None))
        )

    if msg_id is None:
        msg_id = _safe_int(getattr(obj, "message_id", None))
        if msg_id is None and not is_cb:
            msg_id = _safe_int(getattr(obj, "id", None))

    return chat_id, msg_id


def _resolve_target(func: Any, args: tuple, kwargs: dict) -> tuple[int | None, int | None]:
    """Attempt to extract chat_id and message_id from callable target, args, or kwargs."""
    target_obj = getattr(func, "__self__", None)
    chat_id, msg_id = _extract_target_key_ids(target_obj)
    if chat_id is None:
        chat_id = _safe_int(kwargs.get("chat_id"))
    if msg_id is None:
        msg_id = _safe_int(kwargs.get("message_id") or kwargs.get("ids") or kwargs.get("id"))
    if chat_id is None and len(args) > 0:
        chat_id = _safe_int(args[0])
    return chat_id, msg_id


def _is_telethon_callable(func: Any) -> bool:
    """Return True if func or its bound receiver originates from Telethon."""
    if func is None:
        return False
    mod = getattr(func, "__module__", "")
    if isinstance(mod, str) and "telethon" in mod.lower():
        return True
    self_obj = getattr(func, "__self__", None)
    if self_obj is not None:
        self_mod = getattr(type(self_obj), "__module__", "")
        if isinstance(self_mod, str) and "telethon" in self_mod.lower():
            return True
        obj_mod = getattr(self_obj, "__module__", "")
        if isinstance(obj_mod, str) and "telethon" in obj_mod.lower():
            return True
    return False


def _has_pyrogram_client_or_chat(message: Any) -> bool:
    """Return True if message's chat or custom attributes indicate Pyrogram/wzgram (e.g. strict mocks)."""
    try:
        inst_dict = object.__getattribute__(message, "__dict__")
    except AttributeError:
        inst_dict = {}
    candidates = []
    if "_chat" in inst_dict:
        candidates.append(inst_dict["_chat"])
    elif _has_real_attr(message, "chat"):
        try:
            candidates.append(getattr(message, "chat", None))
        except Exception:
            pass
    for obj in candidates:
        if obj is not None:
            m_mod = getattr(type(obj), "__module__", "")
            if isinstance(m_mod, str) and ("pyrogram" in m_mod.lower() or "wzgram" in m_mod.lower()):
                return True
    return False


def _is_telethon_message(message: Any) -> bool:
    """Return True if message uses Telethon's edit(buttons=...) API rather than Pyrogram/wzgram."""
    if message is None:
        return False
    mod = getattr(type(message), "__module__", "")
    mod_lower = mod.lower() if isinstance(mod, str) else ""
    if "telethon" in mod_lower:
        return True
    if "pyrogram" in mod_lower or "wzgram" in mod_lower:
        return False
    if _has_real_attr(message, "client"):
        try:
            c_obj = getattr(message, "client", None)
        except AttributeError:
            c_obj = None
        if c_obj is not None:
            c_mod = getattr(type(c_obj), "__module__", "")
            if isinstance(c_mod, str) and "telethon" in c_mod.lower():
                return True
    if _has_pyrogram_client_or_chat(message):
        return False
    if (
        _has_real_attr(message, "edit")
        and not _has_real_attr(message, "edit_text")
        and not _has_real_attr(message, "edit_message_text")
    ):
        return True
    return False


def _is_pyrogram_message(message: Any) -> bool:
    """Return True only when message belongs to Pyrogram / wzgram and expects reply_markup=."""
    if message is None or _is_telethon_message(message):
        return False
    mod = getattr(type(message), "__module__", "")
    mod_lower = mod.lower() if isinstance(mod, str) else ""
    if "pyrogram" in mod_lower or "wzgram" in mod_lower:
        return True
    if _has_pyrogram_client_or_chat(message):
        return True
    if _has_real_attr(message, "edit_text") or _has_real_attr(message, "edit_message_text"):
        return True
    if _has_real_attr(message, "from_user") and _has_real_attr(message, "data") and not _has_real_attr(message, "query"):
        return True
    inner = _extract_inner_message(message)
    if inner is not None and _is_pyrogram_message(inner):
        return True
    return False


def normalize_parse_mode(parse_mode: Any, is_pyrogram: bool) -> Any:
    """Normalize parse_mode ('html'/'md'/ParseMode) for Telethon or Pyrogram/wzgram."""
    if parse_mode is None:
        return None
    if isinstance(parse_mode, str):
        low = parse_mode.strip().lower()
    elif hasattr(parse_mode, "name"):
        low = str(parse_mode.name).strip().lower()
    else:
        return parse_mode

    if not is_pyrogram:
        if low == "html":
            return "html"
        if low in ("markdown", "md", "default"):
            return "md"
        if low in ("disabled", "none", ""):
            return None
        return parse_mode

    ParseMode = None
    for mod_name in ("wzgram.enums", "pyrogram.enums"):
        try:
            ParseMode = getattr(__import__(mod_name, fromlist=["ParseMode"]), "ParseMode", None)
            if ParseMode is not None:
                break
        except ImportError:
            continue
    if ParseMode is None:
        return parse_mode
    if low == "html":
        return ParseMode.HTML
    if low in ("markdown", "md"):
        return ParseMode.MARKDOWN
    if low in ("disabled", "none"):
        return ParseMode.DISABLED
    if low == "default":
        return ParseMode.DEFAULT
    return parse_mode


def _has_pyrogram_buttons(buttons: Any) -> bool:
    """Return True when buttons is a Pyrogram InlineKeyboardMarkup or row list of InlineKeyboardButton."""
    if hasattr(buttons, "inline_keyboard"):
        return True
    if isinstance(buttons, (list, tuple)):
        rows = buttons if (buttons and isinstance(buttons[0], (list, tuple))) else [buttons]
        for row in rows:
            if isinstance(row, (list, tuple)):
                for btn in row:
                    mod = getattr(type(btn), "__module__", "")
                    if isinstance(mod, str):
                        if "telethon" in mod.lower() or ".raw." in mod.lower():
                            continue
                        if "pyrogram" in mod.lower() or "wzgram" in mod.lower():
                            return True
                    if any(
                        hasattr(btn, attr)
                        for attr in (
                            "callback_data",
                            "copy_text",
                            "switch_inline_query",
                            "switch_inline_query_current_chat",
                            "user_id",
                        )
                    ):
                        return True
    return False


def _normalize_telethon_buttons(buttons: Any) -> Any:
    """Drop None placeholders/empty rows and return None when no valid Telethon buttons remain."""
    if buttons is None:
        return None
    matrix = getattr(buttons, "inline_keyboard", buttons)
    if not isinstance(matrix, (list, tuple)):
        return buttons
    if not matrix:
        return None
    if any(isinstance(row, (list, tuple)) for row in matrix):
        cleaned = []
        for row in matrix:
            if isinstance(row, (list, tuple)):
                row_items = [b for b in row if b is not None]
                if row_items:
                    cleaned.append(row_items)
            elif row is not None:
                cleaned.append([row])
        return cleaned or None
    flat = [b for b in matrix if b is not None]
    return flat or None


def _prepare_edit_call_kwargs(
    message: Any,
    text: str,
    buttons: Any,
    edit_func: Any,
    extra_kwargs: dict[str, Any],
) -> tuple[tuple, dict[str, Any]]:
    """Build positional args and keyword args matching Telethon (buttons=) or Pyrogram (reply_markup=)."""
    edit_kwargs = dict(extra_kwargs)
    disable_preview = edit_kwargs.pop("disable_preview", None)
    target = getattr(edit_func, "__self__", None) or message
    is_pyro = _is_pyrogram_message(target) or (target is not message and _is_pyrogram_message(message))
    is_caption = (edit_func == getattr(message, "edit_caption", None))

    if "parse_mode" in edit_kwargs and edit_kwargs["parse_mode"] is not None:
        edit_kwargs["parse_mode"] = normalize_parse_mode(edit_kwargs["parse_mode"], is_pyrogram=is_pyro)

    if disable_preview is not None:
        if is_pyro:
            if not is_caption:
                edit_kwargs.setdefault("disable_web_page_preview", bool(disable_preview))
        else:
            edit_kwargs.setdefault("link_preview", not bool(disable_preview))

    if is_caption:
        edit_kwargs.pop("disable_web_page_preview", None)
        edit_kwargs.pop("link_preview", None)

    if buttons is not None:
        if is_pyro:
            from bot.utils.msg_utils import convert_buttons_to_pyrogram
            pyro_markup = convert_buttons_to_pyrogram(buttons)
            if pyro_markup is not None:
                edit_kwargs["reply_markup"] = pyro_markup
            else:
                edit_kwargs.pop("reply_markup", None)
        elif _has_pyrogram_buttons(buttons):
            from bot.utils.msg_utils import convert_buttons_to_telethon
            tele_buttons = convert_buttons_to_telethon(buttons)
            edit_kwargs["buttons"] = tele_buttons
        else:
            edit_kwargs["buttons"] = _normalize_telethon_buttons(buttons)
    elif is_pyro and "reply_markup" in edit_kwargs and edit_kwargs["reply_markup"] is not None:
        rm = edit_kwargs["reply_markup"]
        ik = getattr(rm, "inline_keyboard", None)
        if isinstance(ik, (list, tuple)) and len(ik) == 0:
            edit_kwargs.pop("reply_markup", None)

    if is_caption:
        edit_kwargs["caption"] = text
        return (), edit_kwargs
    return (text,), edit_kwargs


def _raise_flood_error(seconds: float, func: Any = None):
    """Raise appropriate FloodWait exception matching the target client library."""
    if _is_telethon_callable(func) and tele_errors:
        raise tele_errors.FloodWaitError(request=None, capture=max(1, int(seconds)))
    if pyro_errors:
        err = pyro_errors.FloodWait(value=int(seconds))
        err.value = seconds
        raise err
    elif tele_errors:
        raise tele_errors.FloodWaitError(request=None, capture=max(1, int(seconds)))
    raise RuntimeError(f"Telegram FloodWait active ({seconds:.0f}s required)")


_GETFILE_QUERY_IDS = frozenset({
    0xBE5335BE, -1090333250,  # upload.GetFile
    0x9156982A, -1856595926,  # upload.GetFileHashes
})

_UPLOAD_PART_QUERY_IDS = frozenset({
    0xDE7B673D, -562337987,   # upload.SaveBigFilePart
    0xB304A621, -1291540959,  # upload.SaveFilePart
})

_in_getfile_gate: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "_in_getfile_gate", default=False
)


def _parse_env_bool(raw: str | None, default: bool) -> bool:
    if raw is None:
        return default
    val = str(raw).strip().lower()
    if val in ("1", "true", "yes", "on", "y"):
        return True
    if val in ("0", "false", "no", "off", "n"):
        return False
    return default


def _unwrap_query(query: Any) -> Any:
    """Unwrap InvokeWithoutUpdates / InvokeWithTakeout wrappers to inspect the inner RPC."""
    cur = query
    for _ in range(3):
        cls_name = type(cur).__name__
        if cls_name in ("InvokeWithoutUpdates", "InvokeWithTakeout", "InvokeWithBusinessConnection"):
            inner = getattr(cur, "query", None)
            if inner is None:
                break
            cur = inner
        else:
            break
    return cur


def _is_getfile_query(query: Any) -> bool:
    """Return True strictly for upload.GetFile / upload.GetFileHashes RPCs; never upload parts."""
    try:
        inner = _unwrap_query(query)
        qid = getattr(inner, "ID", None)
        if qid in _UPLOAD_PART_QUERY_IDS:
            return False
        cls_name = type(inner).__name__
        if "SaveFilePart" in cls_name or "SaveBigFilePart" in cls_name:
            return False
        if qid in _GETFILE_QUERY_IDS:
            return True
        if cls_name in ("GetFile", "GetFileHashes", "GetCdnFile") or "GetFile" in cls_name or "GetCdnFile" in cls_name:
            return True
    except Exception:
        pass
    return False


def _is_floodwait_error(exc: BaseException) -> bool:
    if pyro_errors is not None:
        for attr in ("FloodWait", "FloodPremiumWait"):
            cls = getattr(pyro_errors, attr, None)
            if cls is not None and isinstance(exc, cls):
                return True
    if tele_errors is not None:
        tfw = getattr(tele_errors, "FloodWaitError", None)
        if tfw is not None and isinstance(exc, tfw):
            return True
    return type(exc).__name__ in ("FloodWait", "FloodPremiumWait", "FloodWaitError")


def _extract_floodwait_seconds(exc: BaseException) -> float:
    raw = getattr(exc, "value", None)
    if raw is None:
        raw = getattr(exc, "seconds", None)
    try:
        val = float(raw) if raw is not None else 1.0
    except (TypeError, ValueError):
        val = 1.0
    return val if val > 0.0 else 1.0


def _is_disconnect_error(exc: BaseException) -> bool:
    if isinstance(exc, (ConnectionError, ConnectionResetError, TimeoutError, asyncio.TimeoutError, OSError)):
        return True
    cls_name = type(exc).__name__
    if cls_name in (
        "ConnectionNotInited",
        "RpcConnectFailed",
        "ServiceUnavailable",
        "Timeout",
        "BotResponseTimeout",
    ):
        return True
    msg = str(exc).lower()
    if (
        "connection closed" in msg
        or "connection lost" in msg
        or "connection reset" in msg
        or ("session" in msg and "closed" in msg)
    ):
        return True
    return False


class RingThroughputTracker:
    """Rolling ring-buffer transfer telemetry (last N downloads + last N uploads, rolling MB/s)."""

    def __init__(self, maxlen: int = 10):
        self.maxlen = max(1, int(maxlen))
        self.downloads: deque = deque(maxlen=self.maxlen)
        self.uploads: deque = deque(maxlen=self.maxlen)

    def record_download(self, name: str, size_bytes: int, elapsed_s: float) -> dict[str, Any]:
        sz = max(0, int(size_bytes or 0))
        el = max(0.001, float(elapsed_s or 0.0))
        mbps = (sz / (1024.0 * 1024.0)) / el
        rec = {
            "name": str(name or "file"),
            "bytes": sz,
            "elapsed_s": round(el, 4),
            "mbps": round(mbps, 2),
            "ts": time.time(),
        }
        self.downloads.append(rec)
        return rec

    def record_upload(self, name: str, size_bytes: int, elapsed_s: float) -> dict[str, Any]:
        sz = max(0, int(size_bytes or 0))
        el = max(0.001, float(elapsed_s or 0.0))
        mbps = (sz / (1024.0 * 1024.0)) / el
        rec = {
            "name": str(name or "file"),
            "bytes": sz,
            "elapsed_s": round(el, 4),
            "mbps": round(mbps, 2),
            "ts": time.time(),
        }
        self.uploads.append(rec)
        return rec

    @staticmethod
    def _rolling_mbps(entries: deque) -> float:
        if not entries:
            return 0.0
        total_b = sum(int(e.get("bytes") or 0) for e in entries)
        total_s = sum(float(e.get("elapsed_s") or 0.0) for e in entries)
        if total_b <= 0 or total_s <= 0.0:
            return 0.0
        return round((total_b / (1024.0 * 1024.0)) / total_s, 2)

    def rolling_dl_mbps(self) -> float:
        return self._rolling_mbps(self.downloads)

    def rolling_ul_mbps(self) -> float:
        return self._rolling_mbps(self.uploads)

    def snapshot(self) -> dict[str, Any]:
        return {
            "rolling_dl_mbps": self.rolling_dl_mbps(),
            "rolling_ul_mbps": self.rolling_ul_mbps(),
            "dl_samples": len(self.downloads),
            "ul_samples": len(self.uploads),
            "recent_downloads": list(self.downloads),
            "recent_uploads": list(self.uploads),
        }

    def clear(self) -> None:
        self.downloads.clear()
        self.uploads.clear()


class TelegramMediaGate:
    """
    Centralized concurrency & adaptive AIMD controller for Telegram Media Plane operations.
    Separates media concurrency from the control-plane pacer:
      - Enforces bounded simultaneous download tasks (TELEGRAM_DOWNLOAD_CONCURRENCY, default 1)
        with foreground priority over background CACHE_DL prefetch
      - Enforces bounded simultaneous upload tasks (TELEGRAM_UPLOAD_CONCURRENCY, default 2)
      - Enforces dynamic AIMD concurrency & pacing strictly on upload.GetFile / upload.GetFileHashes
        (TELEGRAM_GETFILE_CONCURRENCY default 2, TELEGRAM_GETFILE_MIN_INTERVAL default 0.08s)
      - Never throttles upload.SaveFilePart or upload.SaveBigFilePart
      - Maintains a global shared cooldown timestamp (_getfile_cooldown_until) to eliminate
        FloodWait and reconnect thundering herds without double-sleeping
      - Tracks per-download & aggregate transport metrics (chunks, floodwaits, disconnects)
    """

    def __init__(
        self,
        download_concurrency: int | None = None,
        upload_concurrency: int | None = None,
        getfile_concurrency: int | None = None,
        getfile_min_interval: float | None = None,
        getfile_adaptive: bool | None = None,
        getfile_max_interval: float | None = None,
        getfile_recovery_streak: int | None = None,
        getfile_idle_decay_seconds: float | None = None,
    ):
        if download_concurrency is None:
            env_dl = os.environ.get("TELEGRAM_DOWNLOAD_CONCURRENCY")
            if env_dl is not None:
                try:
                    self._dl_concurrency = int(env_dl)
                except (ValueError, TypeError):
                    self._dl_concurrency = 1
            else:
                self._dl_concurrency = 1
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
                    self._getfile_concurrency = 2
            else:
                self._getfile_concurrency = 2
        else:
            self._getfile_concurrency = int(getfile_concurrency)

        if getfile_min_interval is None:
            env_gfi = os.environ.get("TELEGRAM_GETFILE_MIN_INTERVAL")
            if env_gfi is not None:
                try:
                    self._getfile_min_interval = float(env_gfi)
                except (ValueError, TypeError):
                    self._getfile_min_interval = 0.08
            else:
                self._getfile_min_interval = 0.08
        else:
            self._getfile_min_interval = float(getfile_min_interval)

        if getfile_adaptive is None:
            self._getfile_adaptive = _parse_env_bool(
                os.environ.get("TELEGRAM_GETFILE_ADAPTIVE"), True
            )
        else:
            self._getfile_adaptive = bool(getfile_adaptive)

        if getfile_max_interval is None:
            env_gfmax = os.environ.get("TELEGRAM_GETFILE_MAX_INTERVAL")
            if env_gfmax is not None:
                try:
                    self._getfile_max_interval = float(env_gfmax)
                except (ValueError, TypeError):
                    self._getfile_max_interval = 1.5
            else:
                self._getfile_max_interval = 1.5
        else:
            self._getfile_max_interval = float(getfile_max_interval)

        if getfile_recovery_streak is None:
            env_gfrs = os.environ.get("TELEGRAM_GETFILE_RECOVERY_STREAK")
            if env_gfrs is not None:
                try:
                    self._getfile_recovery_streak = int(env_gfrs)
                except (ValueError, TypeError):
                    self._getfile_recovery_streak = 20
            else:
                self._getfile_recovery_streak = 20
        else:
            self._getfile_recovery_streak = int(getfile_recovery_streak)

        if getfile_idle_decay_seconds is None:
            env_gfdecay = os.environ.get("TELEGRAM_GETFILE_IDLE_DECAY_SECONDS")
            if env_gfdecay is not None:
                try:
                    self._getfile_idle_decay_seconds = float(env_gfdecay)
                except (ValueError, TypeError):
                    self._getfile_idle_decay_seconds = 300.0
            else:
                self._getfile_idle_decay_seconds = 300.0
        else:
            self._getfile_idle_decay_seconds = float(getfile_idle_decay_seconds)

        self._dl_concurrency = max(1, min(10, self._dl_concurrency))
        self._ul_concurrency = max(1, min(10, self._ul_concurrency))
        self._getfile_concurrency = max(1, min(8, self._getfile_concurrency))
        self._getfile_min_interval = max(0.0, min(2.0, self._getfile_min_interval))
        self._getfile_max_interval = max(
            self._getfile_min_interval, min(10.0, self._getfile_max_interval)
        )
        self._getfile_recovery_streak = max(1, min(500, self._getfile_recovery_streak))
        self._getfile_idle_decay_seconds = max(0.0, min(86400.0, self._getfile_idle_decay_seconds))

        self._dl_semaphore = asyncio.Semaphore(self._dl_concurrency)
        self._ul_semaphore = asyncio.Semaphore(self._ul_concurrency)
        self._dl_release_debt = 0
        self._ul_release_debt = 0

        # Foreground vs. background prefetch coordination
        self._active_downloads = 0
        self._active_fg_downloads = 0
        self._waiting_fg_downloads = 0
        self._fg_idle_event = asyncio.Event()
        self._fg_idle_event.set()
        self._active_prefetch_entries: set[tuple[Any, Callable[[], Any] | None]] = set()

        # Dynamic GetFile AIMD concurrency & pacing state (partitioned per-DC with global ceiling)
        self._effective_getfile_concurrency = self._getfile_concurrency
        self._getfile_in_flight = 0
        self._getfile_permit_event = asyncio.Event()
        self._getfile_permit_event.set()
        self._getfile_lock = asyncio.Lock()
        self._dynamic_interval = self._getfile_min_interval
        self._getfile_cooldown_until = 0.0
        self._last_getfile_dispatch: float | None = None
        self._last_getfile_time = 0.0
        self._clean_streak = 0
        self._interval_healthy_ready = False
        self._last_aimd_log_time = 0.0
        self._dc_states: dict[int, dict[str, Any]] = {}

        # Rolling Transfer Telemetry (last 10 downloads + last 10 uploads)
        self.throughput = RingThroughputTracker(maxlen=10)

        # Transport & AIMD aggregate counters
        self._getfile_chunks_count = 0
        self._getfile_floodwait_count = 0
        self._getfile_disconnect_count = 0
        self._getfile_wait_events = 0
        self._getfile_total_wait_seconds = 0.0
        self._getfile_max_wait_seconds = 0.0
        self._connection_reset_events = 0
        self._last_wait_log_time = 0.0
        self._last_intercepted_fw_mono = 0.0
        self._last_log_reset_mono = 0.0
        self._interceptor_installed = False
        self._active_dl_max_waits: list[list[float]] = []
        self._registered_clients: list[Any] = []
        self._client_getfile_caps: dict[int, int] = {}
        self._client_getfile_sems: dict[int, Any] = {}
        self._client_getfile_debts: dict[int, int] = {}

        self._setup_transport_log_listener()

    def _install_client_sem_debt_hook(self, client: Any, sem: Any) -> None:
        cli_id = id(client)
        prev_sem = self._client_getfile_sems.get(cli_id)
        if prev_sem is not sem:
            cur_val = getattr(sem, "_value", None)
            self._client_getfile_sems[cli_id] = sem
            self._client_getfile_caps[cli_id] = max(1, int(cur_val)) if isinstance(cur_val, int) else max(1, self._getfile_concurrency)
            self._client_getfile_debts.setdefault(cli_id, 0)
        if not getattr(sem, "_tg_gate_debt_wrapped", False) and callable(getattr(sem, "release", None)):
            orig_release = sem.release
            debts = self._client_getfile_debts

            def _debt_aware_release():
                debt = debts.get(cli_id, 0)
                if debt > 0:
                    debts[cli_id] = debt - 1
                    return None
                return orig_release()

            try:
                sem.release = _debt_aware_release
                sem._tg_gate_debt_wrapped = True
            except Exception:
                pass

    def register_client(self, client: Any) -> None:
        """Register a Pyrogram/wzgram Client so live configure() updates its get_file_semaphore."""
        if client is not None and client not in self._registered_clients:
            self._registered_clients.append(client)
            sem = getattr(client, "get_file_semaphore", None)
            if sem is not None and isinstance(getattr(sem, "_value", None), int):
                self._install_client_sem_debt_hook(client, sem)

    def _sync_client_getfile_semaphores(self, new_gf: int) -> None:
        target_cap = max(1, int(new_gf))
        for cli in list(self._registered_clients):
            try:
                sem = getattr(cli, "get_file_semaphore", None)
                if sem is None:
                    continue
                cur_val = getattr(sem, "_value", None)
                if not isinstance(cur_val, int):
                    continue
                self._install_client_sem_debt_hook(cli, sem)
                cli_id = id(cli)
                cur_cap = self._client_getfile_caps.get(cli_id, max(1, cur_val))
                diff = target_cap - cur_cap
                if diff != 0:
                    self._adjust_semaphore(
                        sem,
                        diff,
                        "_client_getfile_unused_debt",
                        debt_map=self._client_getfile_debts,
                        debt_key=cli_id,
                    )
                    self._client_getfile_caps[cli_id] = target_cap
            except Exception:
                pass

    def _adjust_semaphore(
        self,
        sem: asyncio.Semaphore,
        diff: int,
        debt_attr: str,
        *,
        debt_map: dict[Any, int] | None = None,
        debt_key: Any = None,
    ):
        """Safely resize a live semaphore without replacing it underneath waiters."""
        if diff == 0:
            return
        if debt_map is not None:
            debt = int(debt_map.get(debt_key, 0) or 0)
        else:
            debt = getattr(self, debt_attr, 0)
        if diff > 0:
            cancel = min(debt, diff)
            debt -= cancel
            diff -= cancel
            if debt_map is not None:
                debt_map[debt_key] = debt
            else:
                setattr(self, debt_attr, debt)
            for _ in range(diff):
                sem.release()
        else:
            to_shrink = -diff
            cur_val = getattr(sem, "_value", 0)
            waiters = getattr(sem, "_waiters", None) or ()
            has_waiters = any(not w.cancelled() for w in waiters)
            drain = min(to_shrink, max(0, cur_val)) if not has_waiters else 0
            if drain > 0:
                sem._value = cur_val - drain
            new_debt = debt + (to_shrink - drain)
            if debt_map is not None:
                debt_map[debt_key] = new_debt
            else:
                setattr(self, debt_attr, new_debt)

    @asynccontextmanager
    async def _acquire_with_debt(self, sem: asyncio.Semaphore, debt_attr: str):
        await sem.acquire()
        try:
            yield
        finally:
            debt = getattr(self, debt_attr, 0)
            if debt > 0:
                setattr(self, debt_attr, debt - 1)
            else:
                sem.release()

    def _get_dc_state(self, dc_id: int = 0) -> dict[str, Any]:
        """Return (or initialize) per-DC AIMD pacing & cooldown state."""
        dc = int(dc_id or 0)
        st = self._dc_states.get(dc)
        if st is None:
            now = time.monotonic()
            st = {
                "dc_id": dc,
                "cooldown_until": 0.0,
                "dynamic_interval": self._getfile_min_interval,
                "effective_concurrency": self._getfile_concurrency,
                "clean_streak": 0,
                "interval_healthy_ready": False,
                "last_dispatch": None,
                "last_error_ts": 0.0,
                "last_activity_ts": now,
                "in_flight": 0,
                "permit_event": asyncio.Event(),
                "lock": asyncio.Lock(),
                "floodwaits": 0,
                "disconnects": 0,
                "chunks": 0,
            }
            st["permit_event"].set()
            self._dc_states[dc] = st
        return st

    def _maybe_decay_dc_state(self, st: dict[str, Any], now: float | None = None) -> bool:
        """Reset an idle DC's AIMD backoff once `self._getfile_idle_decay_seconds` have passed error-free."""
        if not self._getfile_adaptive or self._getfile_idle_decay_seconds <= 0.0:
            return False
        old_conc = int(st.get("effective_concurrency", self._getfile_concurrency))
        old_iv = float(st.get("dynamic_interval", self._getfile_min_interval))
        is_penalized = (
            old_conc < self._getfile_concurrency
            or old_iv > (self._getfile_min_interval + 1e-6)
            or int(st.get("clean_streak", 0)) > 0
            or bool(st.get("interval_healthy_ready"))
        )
        if not is_penalized:
            return False

        cur = time.monotonic() if now is None else float(now)
        if cur < float(st.get("cooldown_until") or 0.0):
            return False
        ref_ts = float(st.get("last_error_ts") or 0.0)
        if ref_ts <= 0.0:
            ref_ts = float(st.get("last_activity_ts") or 0.0)
        if ref_ts <= 0.0 or (cur - ref_ts) < self._getfile_idle_decay_seconds:
            return False

        st["effective_concurrency"] = self._getfile_concurrency
        st["dynamic_interval"] = self._getfile_min_interval
        st["clean_streak"] = 0
        st["interval_healthy_ready"] = False
        dc = int(st.get("dc_id", 0) or 0)
        if dc == 0:
            self._effective_getfile_concurrency = self._getfile_concurrency
            self._dynamic_interval = self._getfile_min_interval
            self._clean_streak = 0
            self._interval_healthy_ready = False
        if old_conc != self._getfile_concurrency or abs(old_iv - self._getfile_min_interval) >= 1e-6:
            dc_tag = f" dc={dc}" if dc else ""
            LOGS.info(
                f"[TelegramMediaGate] GetFile AIMD idle reset (idle={cur - ref_ts:.1f}s{dc_tag}): "
                f"eff_conc={old_conc}->{self._getfile_concurrency}, "
                f"interval={old_iv:.3f}s->{self._getfile_min_interval:.3f}s"
            )
        return True

    def _decay_idle_dc_states(self, now: float | None = None) -> bool:
        """Apply idle decay across all tracked DC states and resync permit events if any changed."""
        if not self._dc_states:
            return False
        cur = time.monotonic() if now is None else float(now)
        decayed = False
        for st in self._dc_states.values():
            if self._maybe_decay_dc_state(st, now=cur):
                decayed = True
        if decayed:
            self._sync_getfile_permit_event()
        return decayed

    def _sync_getfile_permit_event(self, dc_id: int | None = None):
        if self._getfile_in_flight < self._effective_getfile_concurrency and self._getfile_in_flight < self._getfile_concurrency:
            self._getfile_permit_event.set()
        else:
            self._getfile_permit_event.clear()
        dcs = [self._dc_states[int(dc_id)]] if (dc_id is not None and int(dc_id) in self._dc_states) else list(self._dc_states.values())
        for st in dcs:
            eff_cap = min(self._getfile_concurrency, st["effective_concurrency"])
            if st["in_flight"] < eff_cap and self._getfile_in_flight < self._getfile_concurrency:
                st["permit_event"].set()
            else:
                st["permit_event"].clear()

    def configure(
        self,
        download_concurrency: int | None = None,
        upload_concurrency: int | None = None,
        getfile_concurrency: int | None = None,
        getfile_min_interval: float | None = None,
        getfile_adaptive: bool | None = None,
        getfile_max_interval: float | None = None,
        getfile_recovery_streak: int | None = None,
        getfile_idle_decay_seconds: float | None = None,
    ):
        """Dynamically reconfigures media download, upload, and GetFile AIMD parameters."""
        if download_concurrency is not None:
            new_dl = max(1, min(10, int(download_concurrency)))
            diff = new_dl - self._dl_concurrency
            self._dl_concurrency = new_dl
            self._adjust_semaphore(self._dl_semaphore, diff, "_dl_release_debt")
            self._sync_client_getfile_semaphores(max(self._dl_concurrency, self._getfile_concurrency))
        if upload_concurrency is not None:
            new_ul = max(1, min(10, int(upload_concurrency)))
            diff = new_ul - self._ul_concurrency
            self._ul_concurrency = new_ul
            self._adjust_semaphore(self._ul_semaphore, diff, "_ul_release_debt")
        if getfile_concurrency is not None:
            old_gf = self._getfile_concurrency
            new_gf = max(1, min(8, int(getfile_concurrency)))
            self._getfile_concurrency = new_gf
            if self._effective_getfile_concurrency == old_gf or self._effective_getfile_concurrency > new_gf:
                self._effective_getfile_concurrency = new_gf
            for st in self._dc_states.values():
                if st["effective_concurrency"] == old_gf or st["effective_concurrency"] > new_gf:
                    st["effective_concurrency"] = new_gf
            self._sync_getfile_permit_event()
            self._sync_client_getfile_semaphores(max(self._dl_concurrency, new_gf))
        if getfile_min_interval is not None:
            old_base = self._getfile_min_interval
            new_base = max(0.0, min(2.0, float(getfile_min_interval)))
            self._getfile_min_interval = new_base
            self._getfile_max_interval = max(self._getfile_max_interval, new_base)
            if self._dynamic_interval == old_base or self._dynamic_interval < new_base:
                self._dynamic_interval = new_base
            for st in self._dc_states.values():
                if st["dynamic_interval"] == old_base or st["dynamic_interval"] < new_base:
                    st["dynamic_interval"] = new_base
        if getfile_adaptive is not None:
            self._getfile_adaptive = bool(getfile_adaptive)
            if not self._getfile_adaptive:
                self._effective_getfile_concurrency = self._getfile_concurrency
                self._dynamic_interval = self._getfile_min_interval
                for st in self._dc_states.values():
                    st["effective_concurrency"] = self._getfile_concurrency
                    st["dynamic_interval"] = self._getfile_min_interval
                self._sync_getfile_permit_event()
        if getfile_max_interval is not None:
            self._getfile_max_interval = max(
                self._getfile_min_interval, min(10.0, float(getfile_max_interval))
            )
            self._dynamic_interval = min(self._dynamic_interval, self._getfile_max_interval)
            for st in self._dc_states.values():
                st["dynamic_interval"] = min(st["dynamic_interval"], self._getfile_max_interval)
        if getfile_recovery_streak is not None:
            self._getfile_recovery_streak = max(1, min(500, int(getfile_recovery_streak)))
        if getfile_idle_decay_seconds is not None:
            self._getfile_idle_decay_seconds = max(0.0, min(86400.0, float(getfile_idle_decay_seconds)))

    def has_foreground_download(self) -> bool:
        return self._active_fg_downloads > 0 or self._waiting_fg_downloads > 0

    def _preempt_active_prefetches(self):
        """Cancel in-flight background CACHE_DL prefetches so foreground downloads are never starved."""
        entries = [
            (task, cancel_cb) for task, cancel_cb in self._active_prefetch_entries
            if task is not None and not task.done() and not task.cancelling()
        ]
        if not entries:
            return
        LOGS.info(
            "[TelegramMediaGate] Preempting background CACHE_DL prefetch to prioritize foreground download"
        )
        for task, cancel_cb in entries:
            # A callback can already cancel its owner, and another foreground
            # waiter can arrive while that owner is cleaning its staging file.
            # Do not deliver another CancelledError during the same lease.
            if task.done() or task.cancelling():
                continue
            try:
                if callable(cancel_cb):
                    cancel_cb()
            except Exception:
                pass
            try:
                if not task.done() and not task.cancelling():
                    task.cancel()
            except Exception:
                pass

    @asynccontextmanager
    async def download_slot(
        self,
        *,
        is_prefetch: bool = False,
        cancel_prefetch_cb: Callable[[], Any] | None = None,
    ):
        """
        Acquires a dedicated media download slot and logs transport summary on completion.
        Foreground downloads (is_prefetch=False) strictly outrank background CACHE_DL
        prefetches (is_prefetch=True) and preempt an active prefetch if no slot is free.
        """
        if is_prefetch:
            while True:
                while self._active_fg_downloads > 0 or self._waiting_fg_downloads > 0:
                    await self._fg_idle_event.wait()

                if self._dl_semaphore._value <= 0:
                    LOGS.debug("[TelegramMediaGate] prefetch waiting for download slot")
                async with self._acquire_with_debt(self._dl_semaphore, "_dl_release_debt"):
                    # If a foreground download arrived while we waited, yield the slot immediately.
                    if self._active_fg_downloads > 0 or self._waiting_fg_downloads > 0:
                        continue
                    cur_task = asyncio.current_task()
                    entry = (cur_task, cancel_prefetch_cb)
                    self._active_prefetch_entries.add(entry)
                    active = max(0, self._dl_concurrency - self._dl_semaphore._value)
                    LOGS.debug(
                        f"[TelegramMediaGate] prefetch download slot acquired | "
                        f"active={active}/{self._dl_concurrency}"
                    )
                    start_time = time.monotonic()
                    initial_chunks = self._getfile_chunks_count
                    initial_waits = self._getfile_wait_events
                    initial_wait_sec = self._getfile_total_wait_seconds
                    initial_resets = self._connection_reset_events
                    slot_max_wait = [0.0]
                    self._active_dl_max_waits.append(slot_max_wait)
                    self._active_downloads += 1
                    try:
                        yield
                    finally:
                        self._active_downloads = max(0, self._active_downloads - 1)
                        self._active_prefetch_entries.discard(entry)
                        try:
                            self._active_dl_max_waits.remove(slot_max_wait)
                        except ValueError:
                            pass
                        elapsed_dl = time.monotonic() - start_time
                        dl_chunks = self._getfile_chunks_count - initial_chunks
                        dl_waits = self._getfile_wait_events - initial_waits
                        dl_wait_sec = self._getfile_total_wait_seconds - initial_wait_sec
                        dl_resets = self._connection_reset_events - initial_resets
                        LOGS.info(
                            f"[TelegramMediaGate] download completed | duration={elapsed_dl:.1f}s | "
                            f"chunks={dl_chunks} | wait_events={dl_waits} | "
                            f"total_wait={dl_wait_sec:.1f}s | max_wait={slot_max_wait[0]:.1f}s | "
                            f"resets={dl_resets}"
                        )
                    return

        # Foreground download path: never starved by background prefetch
        self._waiting_fg_downloads += 1
        self._fg_idle_event.clear()
        acquired = False
        try:
            if self._dl_semaphore._value <= 0:
                if self._active_prefetch_entries:
                    self._preempt_active_prefetches()
                else:
                    LOGS.debug("[TelegramMediaGate] waiting for download slot")
            async with self._acquire_with_debt(self._dl_semaphore, "_dl_release_debt"):
                self._waiting_fg_downloads = max(0, self._waiting_fg_downloads - 1)
                self._active_fg_downloads += 1
                acquired = True
                active = max(0, self._dl_concurrency - self._dl_semaphore._value)
                LOGS.debug(
                    f"[TelegramMediaGate] download slot acquired | active={active}/{self._dl_concurrency}"
                )
                start_time = time.monotonic()
                initial_chunks = self._getfile_chunks_count
                initial_waits = self._getfile_wait_events
                initial_wait_sec = self._getfile_total_wait_seconds
                initial_resets = self._connection_reset_events
                slot_max_wait = [0.0]
                self._active_downloads += 1
                self._active_dl_max_waits.append(slot_max_wait)
                try:
                    yield
                finally:
                    self._active_downloads = max(0, self._active_downloads - 1)
                    self._active_fg_downloads = max(0, self._active_fg_downloads - 1)
                    if self._active_fg_downloads == 0 and self._waiting_fg_downloads == 0:
                        self._fg_idle_event.set()
                    try:
                        self._active_dl_max_waits.remove(slot_max_wait)
                    except ValueError:
                        pass
                    elapsed_dl = time.monotonic() - start_time
                    dl_chunks = self._getfile_chunks_count - initial_chunks
                    dl_waits = self._getfile_wait_events - initial_waits
                    dl_wait_sec = self._getfile_total_wait_seconds - initial_wait_sec
                    dl_resets = self._connection_reset_events - initial_resets
                    LOGS.info(
                        f"[TelegramMediaGate] download completed | duration={elapsed_dl:.1f}s | "
                        f"chunks={dl_chunks} | wait_events={dl_waits} | "
                        f"total_wait={dl_wait_sec:.1f}s | max_wait={slot_max_wait[0]:.1f}s | "
                        f"resets={dl_resets}"
                    )
        finally:
            if not acquired:
                self._waiting_fg_downloads = max(0, self._waiting_fg_downloads - 1)
                if self._active_fg_downloads == 0 and self._waiting_fg_downloads == 0:
                    self._fg_idle_event.set()

    @asynccontextmanager
    async def upload_slot(self):
        """Acquires a dedicated media upload slot."""
        if self._ul_semaphore._value <= 0:
            LOGS.debug("[TelegramMediaGate] waiting for upload slot")
        async with self._acquire_with_debt(self._ul_semaphore, "_ul_release_debt"):
            active = max(0, self._ul_concurrency - self._ul_semaphore._value)
            LOGS.debug(f"[TelegramMediaGate] upload slot acquired | active={active}/{self._ul_concurrency}")
            try:
                yield
            finally:
                pass

    async def _sleep_until_cooldown_clear(self, dc_id: int = 0):
        """Wait out any active GetFile cooldown for `dc_id` without holding locks or permits."""
        dc = int(dc_id or 0)
        while True:
            now = time.monotonic()
            st = self._get_dc_state(dc)
            cd_until = max(st["cooldown_until"], self._getfile_cooldown_until) if dc == 0 else st["cooldown_until"]
            rem = cd_until - now
            if rem <= 0.0:
                return
            await asyncio.sleep(rem)
            # Guard against mocked no-op asyncio.sleep in unit tests
            if rem > 0.01 and (time.monotonic() - now) < min(0.0005, rem * 0.1):
                return

    @asynccontextmanager
    async def getfile_slot(self, dc_id: int = 0):
        """
        Acquires a dynamic per-DC upload.GetFile transmission permit bounded by both
        the DC's AIMD effective concurrency and the global ceiling, enforcing per-DC
        cooldown + AIMD inter-request pacing without holding locks or permits across waits.
        """
        dc = int(dc_id or 0)
        st = self._get_dc_state(dc)
        if self._maybe_decay_dc_state(st):
            self._sync_getfile_permit_event(dc)
        st["last_activity_ts"] = time.monotonic()
        holding_permit = False
        try:
            while True:
                # 1. Wait out active DC cooldown before claiming a permit
                await self._sleep_until_cooldown_clear(dc)

                # 2. Acquire dynamic permit bounded by per-DC effective concurrency AND global ceiling
                while True:
                    dc_eff = self._effective_getfile_concurrency if dc == 0 else st["effective_concurrency"]
                    eff_cap = min(self._getfile_concurrency, dc_eff)
                    if st["in_flight"] < eff_cap and self._getfile_in_flight < self._getfile_concurrency:
                        break
                    st["permit_event"].clear()
                    await st["permit_event"].wait()
                    await self._sleep_until_cooldown_clear(dc)

                self._getfile_in_flight += 1
                st["in_flight"] += 1
                holding_permit = True
                self._sync_getfile_permit_event()

                # 3. Enforce max(dc_cooldown_until, last_dispatch + interval)
                cooldown_wait = 0.0
                pacing_wait = 0.0
                before_sleep = 0.0
                async with st["lock"]:
                    now = time.monotonic()
                    cd_until = max(st["cooldown_until"], self._getfile_cooldown_until) if dc == 0 else st["cooldown_until"]
                    if cd_until > now:
                        cooldown_wait = cd_until - now
                        before_sleep = now
                    else:
                        dyn_iv = self._dynamic_interval if dc == 0 else st["dynamic_interval"]
                        interval = dyn_iv if self._getfile_adaptive else self._getfile_min_interval
                        last_disp = self._last_getfile_dispatch if (dc == 0 and self._last_getfile_dispatch is not None) else st["last_dispatch"]
                        if interval > 0.0 and last_disp is not None:
                            pacing_target = last_disp + interval
                        else:
                            pacing_target = now
                        if pacing_target <= now:
                            st["last_dispatch"] = now
                            if dc == 0:
                                self._last_getfile_dispatch = now
                            self._last_getfile_time = now
                            break
                        # Reserve staggered pacing slot and sleep outside the lock
                        st["last_dispatch"] = pacing_target
                        if dc == 0:
                            self._last_getfile_dispatch = pacing_target
                        self._last_getfile_time = pacing_target
                        pacing_wait = pacing_target - now
                        before_sleep = now

                if cooldown_wait > 0.0:
                    # Release permit before sleeping out cooldown
                    self._getfile_in_flight = max(0, self._getfile_in_flight - 1)
                    st["in_flight"] = max(0, st["in_flight"] - 1)
                    holding_permit = False
                    self._sync_getfile_permit_event()
                    await asyncio.sleep(cooldown_wait)
                    if cooldown_wait > 0.01 and (time.monotonic() - before_sleep) < min(0.0005, cooldown_wait * 0.1):
                        self._getfile_in_flight += 1
                        st["in_flight"] += 1
                        holding_permit = True
                        self._sync_getfile_permit_event()
                        async with st["lock"]:
                            now2 = time.monotonic()
                            st["last_dispatch"] = now2
                            if dc == 0:
                                self._last_getfile_dispatch = now2
                            self._last_getfile_time = now2
                        break
                    continue

                if pacing_wait > 0.0:
                    await asyncio.sleep(pacing_wait)
                    # If a sibling on the same DC hit FloodWait/disconnect while we slept, release permit & honor cooldown
                    cur_cd = max(st["cooldown_until"], self._getfile_cooldown_until) if dc == 0 else st["cooldown_until"]
                    if cur_cd > time.monotonic():
                        if pacing_wait > 0.01 and (time.monotonic() - before_sleep) < min(0.0005, pacing_wait * 0.1):
                            break
                        self._getfile_in_flight = max(0, self._getfile_in_flight - 1)
                        st["in_flight"] = max(0, st["in_flight"] - 1)
                        holding_permit = False
                        self._sync_getfile_permit_event()
                        continue
                    break

            self._getfile_chunks_count += 1
            st["chunks"] += 1
            st["last_activity_ts"] = time.monotonic()
            yield
        finally:
            if holding_permit:
                self._getfile_in_flight = max(0, self._getfile_in_flight - 1)
                st["in_flight"] = max(0, st["in_flight"] - 1)
                self._sync_getfile_permit_event()

    def record_getfile_floodwait(self, wait_seconds: float, *, dc_id: int = 0):
        """Apply per-DC AIMD backoff & cooldown on upload.GetFile FloodWait."""
        dc = int(dc_id or 0)
        st = self._get_dc_state(dc)
        wait_sec = max(0.1, float(wait_seconds))
        now = time.monotonic()
        self._getfile_floodwait_count += 1
        st["floodwaits"] += 1
        st["last_error_ts"] = now
        st["last_activity_ts"] = now
        self._last_intercepted_fw_mono = now
        self.record_transport_wait(wait_sec)

        if not self._getfile_adaptive:
            return

        old_conc = self._effective_getfile_concurrency if dc == 0 else st["effective_concurrency"]
        old_iv = self._dynamic_interval if dc == 0 else st["dynamic_interval"]
        jitter = random.uniform(0.25, 0.50)
        cooldown_target = now + wait_sec + jitter
        st["cooldown_until"] = max(st["cooldown_until"], cooldown_target)

        new_conc = max(1, old_conc - 1)
        new_iv = min(
            self._getfile_max_interval,
            max(self._getfile_min_interval, round(old_iv * 2.0 + 0.12, 4)),
        )
        st["effective_concurrency"] = new_conc
        st["dynamic_interval"] = new_iv
        st["clean_streak"] = 0
        st["interval_healthy_ready"] = False

        if dc == 0:
            self._getfile_cooldown_until = max(self._getfile_cooldown_until, cooldown_target)
            self._effective_getfile_concurrency = new_conc
            self._dynamic_interval = new_iv
            self._clean_streak = 0
            self._interval_healthy_ready = False
        self._sync_getfile_permit_event()

        state_changed = new_conc != old_conc or abs(new_iv - old_iv) >= 1e-6
        if state_changed or (now - self._last_aimd_log_time) >= 2.0:
            self._last_aimd_log_time = now
            dc_tag = f" dc={dc}" if dc else ""
            LOGS.warning(
                f"[TelegramMediaGate] GetFile AIMD backoff (FloodWait {wait_sec:.1f}s{dc_tag}): "
                f"eff_conc={old_conc}->{new_conc}, "
                f"interval={old_iv:.3f}s->{new_iv:.3f}s, "
                f"cooldown={max(0.0, st['cooldown_until'] - now):.2f}s "
                f"(floodwaits={self._getfile_floodwait_count})"
            )

    def record_getfile_disconnect(self, exc: BaseException | None = None, *, dc_id: int = 0):
        """Apply per-DC AIMD backoff & cooldown on upload.GetFile server disconnect."""
        dc = int(dc_id or 0)
        st = self._get_dc_state(dc)
        now = time.monotonic()
        self._getfile_disconnect_count += 1
        st["disconnects"] += 1
        st["last_error_ts"] = now
        st["last_activity_ts"] = now
        if (now - self._last_log_reset_mono) >= 0.25:
            self._connection_reset_events += 1

        if not self._getfile_adaptive:
            return

        old_conc = self._effective_getfile_concurrency if dc == 0 else st["effective_concurrency"]
        old_iv = self._dynamic_interval if dc == 0 else st["dynamic_interval"]
        cooldown_dur = random.uniform(0.75, 1.25)
        cooldown_target = now + cooldown_dur
        st["cooldown_until"] = max(st["cooldown_until"], cooldown_target)

        new_conc = 1
        new_iv = min(
            self._getfile_max_interval,
            max(self._getfile_min_interval, round(old_iv * 2.0 + 0.15, 4)),
        )
        st["effective_concurrency"] = new_conc
        st["dynamic_interval"] = new_iv
        st["clean_streak"] = 0
        st["interval_healthy_ready"] = False

        if dc == 0:
            self._getfile_cooldown_until = max(self._getfile_cooldown_until, cooldown_target)
            self._effective_getfile_concurrency = new_conc
            self._dynamic_interval = new_iv
            self._clean_streak = 0
            self._interval_healthy_ready = False
        self._sync_getfile_permit_event()

        state_changed = new_conc != old_conc or abs(new_iv - old_iv) >= 1e-6
        if state_changed or (now - self._last_aimd_log_time) >= 2.0:
            self._last_aimd_log_time = now
            err_name = type(exc).__name__ if exc is not None else "ConnectionReset"
            dc_tag = f" dc={dc}" if dc else ""
            LOGS.warning(
                f"[TelegramMediaGate] GetFile AIMD backoff (disconnect {err_name}{dc_tag}): "
                f"eff_conc={old_conc}->{new_conc}, "
                f"interval={old_iv:.3f}s->{new_iv:.3f}s, "
                f"cooldown={max(0.0, st['cooldown_until'] - now):.2f}s "
                f"(disconnects={self._getfile_disconnect_count})"
            )

    def record_getfile_success(self, *, dc_id: int = 0):
        """Track clean per-DC upload.GetFile calls and cautiously recover AIMD pacing & concurrency."""
        if not self._getfile_adaptive:
            return

        dc = int(dc_id or 0)
        st = self._get_dc_state(dc)
        st["last_activity_ts"] = time.monotonic()
        if dc == 0:
            st["clean_streak"] = self._clean_streak + 1
            self._clean_streak = st["clean_streak"]
        else:
            st["clean_streak"] += 1

        if st["clean_streak"] < self._getfile_recovery_streak:
            return

        st["clean_streak"] = 0
        if dc == 0:
            self._clean_streak = 0

        old_conc = self._effective_getfile_concurrency if dc == 0 else st["effective_concurrency"]
        old_iv = self._dynamic_interval if dc == 0 else st["dynamic_interval"]
        new_conc = old_conc
        new_iv = old_iv
        base = self._getfile_min_interval
        healthy_threshold = max(base * 1.5, base + 0.05)

        if new_iv > base:
            if new_iv <= 0.08 and base < 0.08:
                decayed = min(round(new_iv * 0.85, 4), round(new_iv - 0.015, 4))
                if decayed <= base + 0.005:
                    decayed = base
            else:
                decayed = round(new_iv * 0.85, 4)
                if decayed <= base + 0.001:
                    decayed = base
            new_iv = max(base, decayed)

        ready_flag = self._interval_healthy_ready if dc == 0 else st["interval_healthy_ready"]
        if new_conc < self._getfile_concurrency:
            if ready_flag:
                new_conc = min(self._getfile_concurrency, new_conc + 1)
                ready_flag = False
            elif new_iv <= healthy_threshold:
                ready_flag = True
        else:
            ready_flag = False

        st["effective_concurrency"] = new_conc
        st["dynamic_interval"] = new_iv
        st["interval_healthy_ready"] = ready_flag
        if dc == 0:
            self._effective_getfile_concurrency = new_conc
            self._dynamic_interval = new_iv
            self._interval_healthy_ready = ready_flag
        self._sync_getfile_permit_event()

        if new_conc != old_conc or abs(new_iv - old_iv) >= 1e-6:
            dc_tag = f" dc={dc}" if dc else ""
            LOGS.info(
                f"[TelegramMediaGate] GetFile AIMD recovery (streak={self._getfile_recovery_streak}{dc_tag}): "
                f"eff_conc={old_conc}->{new_conc}, "
                f"interval={old_iv:.3f}s->{new_iv:.3f}s"
            )

    @staticmethod
    def _refresh_session_last_used(sess: Any, now: float | None = None) -> None:
        if sess is not None and hasattr(sess, "last_used"):
            try:
                sess.last_used = time.monotonic() if now is None else now
            except Exception:
                pass

    async def _execute_getfile_rpc(
        self, func: Callable, *args: Any, dc_id: int = 0, **kwargs: Any
    ) -> Any:
        """Execute a single upload.GetFile wire RPC inside the per-DC AIMD slot."""
        dc = int(dc_id or 0)
        sess_obj = args[0] if args else None
        self._refresh_session_last_used(sess_obj)
        async with self.getfile_slot(dc_id=dc):
            self._refresh_session_last_used(sess_obj)
            try:
                res = await func(*args, **kwargs)
            except Exception as exc:
                if _is_floodwait_error(exc):
                    self.record_getfile_floodwait(_extract_floodwait_seconds(exc), dc_id=dc)
                elif _is_disconnect_error(exc):
                    self.record_getfile_disconnect(exc, dc_id=dc)
                raise
            else:
                self.record_getfile_success(dc_id=dc)
                return res

    async def execute_download(self, func: Callable, *args: Any, **kwargs: Any) -> Any:
        async with self.download_slot():
            pfunc = partial(func, *args, **kwargs)
            return await pfunc()

    async def execute_upload(self, func: Callable, *args: Any, **kwargs: Any) -> Any:
        async with self.upload_slot():
            pfunc = partial(func, *args, **kwargs)
            return await pfunc()

    def snapshot_aimd_counters(self) -> dict[str, Any]:
        eff_c, eff_iv = self._aggregate_aimd_state()
        return {
            "floodwaits": self._getfile_floodwait_count,
            "disconnects": self._getfile_disconnect_count,
            "chunks": self._getfile_chunks_count,
            "eff_conc": eff_c,
            "eff_interval": eff_iv,
            "dc_chunks": {dc: int(st.get("chunks", 0)) for dc, st in self._dc_states.items()},
        }

    def log_download_complete(
        self,
        name: str,
        size_bytes: int,
        elapsed: float,
        start_snapshot: dict[str, Any] | None = None,
    ) -> None:
        """Emit concise per-download throughput & rate-limit telemetry summary and update rolling tracker."""
        self.throughput.record_download(name, size_bytes, elapsed)
        snap = start_snapshot or {}
        size_mb = max(0.0, float(size_bytes)) / (1024.0 * 1024.0)
        elapsed_s = max(0.0, float(elapsed))
        mbps = size_mb / max(elapsed_s, 0.001)
        fw = max(0, self._getfile_floodwait_count - int(snap.get("floodwaits", 0)))
        dc = max(0, self._getfile_disconnect_count - int(snap.get("disconnects", 0)))
        start_dc_chunks = snap.get("dc_chunks") or {}
        active_dcs = [
            dc_k
            for dc_k, st in self._dc_states.items()
            if int(st.get("chunks", 0)) > int(start_dc_chunks.get(dc_k, 0))
        ]
        eff_c, eff_iv = self._aggregate_aimd_state(dc_ids=active_dcs or None)
        LOGS.info(
            f"[TelegramMedia] Download complete: {name} "
            f"({size_mb:.1f} MB in {elapsed_s:.1f}s, {mbps:.2f} MB/s | "
            f"floodwaits={fw}, disconnects={dc}, eff_conc={eff_c}, eff_interval={eff_iv:.3f}s)"
        )

    def _aggregate_aimd_state(self, dc_ids: Any | None = None) -> tuple[int, float]:
        """Compute effective aggregate AIMD concurrency (min) and interval (max) across active DCs."""
        now = time.monotonic()
        self._decay_idle_dc_states(now=now)
        if dc_ids:
            selected = [self._dc_states[int(d)] for d in dc_ids if int(d) in self._dc_states]
            if selected:
                eff_c = min(int(st["effective_concurrency"]) for st in selected)
                eff_iv = max(float(st["dynamic_interval"]) for st in selected)
                return eff_c, eff_iv
        if self._dc_states:
            recent = [
                st
                for st in self._dc_states.values()
                if st["in_flight"] > 0
                or self._getfile_idle_decay_seconds <= 0.0
                or (now - float(st.get("last_activity_ts") or 0.0)) < self._getfile_idle_decay_seconds
            ]
            pool = recent or list(self._dc_states.values())
            eff_c = min(int(st["effective_concurrency"]) for st in pool)
            eff_iv = max(float(st["dynamic_interval"]) for st in pool)
            return eff_c, eff_iv
        return self._effective_getfile_concurrency, self._dynamic_interval

    def log_upload_complete(
        self,
        name: str,
        size_bytes: int,
        elapsed: float,
    ) -> None:
        """Record completed Telegram upload in rolling throughput tracker."""
        rec = self.throughput.record_upload(name, size_bytes, elapsed)
        size_mb = max(0.0, float(size_bytes)) / (1024.0 * 1024.0)
        LOGS.info(
            f"[TelegramMedia] Upload complete: {name} "
            f"({size_mb:.1f} MB in {rec['elapsed_s']:.1f}s, {rec['mbps']:.2f} MB/s)"
        )

    def record_transport_wait(self, wait_seconds: float):
        w = float(wait_seconds)
        self._getfile_wait_events += 1
        self._getfile_total_wait_seconds += w
        self._getfile_max_wait_seconds = max(self._getfile_max_wait_seconds, w)
        for slot_hw in self._active_dl_max_waits:
            slot_hw[0] = max(slot_hw[0], w)

    def record_connection_reset(self):
        self._last_log_reset_mono = time.monotonic()
        self._connection_reset_events += 1

    def get_per_dc_stats(self) -> dict[int, dict[str, Any]]:
        now = time.monotonic()
        self._decay_idle_dc_states(now=now)
        return {
            dc: {
                "effective_concurrency": st["effective_concurrency"],
                "dynamic_interval": round(st["dynamic_interval"], 4),
                "cooldown_remaining": round(max(0.0, st["cooldown_until"] - now), 2),
                "in_flight": st["in_flight"],
                "chunks": st["chunks"],
                "floodwaits": st["floodwaits"],
                "disconnects": st["disconnects"],
            }
            for dc, st in self._dc_states.items()
        }

    def get_transport_stats(self) -> dict[str, Any]:
        eff_c, eff_iv = self._aggregate_aimd_state()
        return {
            "chunks": self._getfile_chunks_count,
            "floodwaits": self._getfile_floodwait_count,
            "disconnects": self._getfile_disconnect_count,
            "wait_events": self._getfile_wait_events,
            "total_wait_seconds": round(self._getfile_total_wait_seconds, 2),
            "max_wait_seconds": round(self._getfile_max_wait_seconds, 2),
            "connection_resets": self._connection_reset_events,
            "effective_getfile_concurrency": eff_c,
            "dynamic_getfile_interval": round(eff_iv, 4),
            "clean_streak": self._clean_streak,
            "per_dc": self.get_per_dc_stats(),
            "throughput": self.throughput.snapshot(),
        }

    def reset_transport_stats(self):
        self._getfile_chunks_count = 0
        self._getfile_floodwait_count = 0
        self._getfile_disconnect_count = 0
        self._getfile_wait_events = 0
        self._getfile_total_wait_seconds = 0.0
        self._getfile_max_wait_seconds = 0.0
        self._connection_reset_events = 0
        self._last_intercepted_fw_mono = 0.0
        self._last_log_reset_mono = 0.0
        self.throughput.clear()

    def get_status(self) -> dict[str, Any]:
        eff_c, eff_iv = self._aggregate_aimd_state()
        return {
            "download_concurrency": self._dl_concurrency,
            "active_downloads": max(0, self._dl_concurrency - self._dl_semaphore._value),
            "upload_concurrency": self._ul_concurrency,
            "active_uploads": max(0, self._ul_concurrency - self._ul_semaphore._value),
            "getfile_concurrency": self._getfile_concurrency,
            "effective_getfile_concurrency": eff_c,
            "active_getfile": self._getfile_in_flight,
            "getfile_min_interval": self._getfile_min_interval,
            "dynamic_getfile_interval": round(eff_iv, 4),
            "getfile_adaptive": self._getfile_adaptive,
            "getfile_max_interval": self._getfile_max_interval,
            "getfile_recovery_streak": self._getfile_recovery_streak,
            "per_dc": self.get_per_dc_stats(),
            "throughput": self.throughput.snapshot(),
            "transport_stats": self.get_transport_stats(),
        }

    def reset(self):
        self._dl_semaphore = asyncio.Semaphore(self._dl_concurrency)
        self._ul_semaphore = asyncio.Semaphore(self._ul_concurrency)
        self._dl_release_debt = 0
        self._ul_release_debt = 0
        self._active_downloads = 0
        self._active_fg_downloads = 0
        self._waiting_fg_downloads = 0
        self._fg_idle_event = asyncio.Event()
        self._fg_idle_event.set()
        self._active_prefetch_entries.clear()
        self._effective_getfile_concurrency = self._getfile_concurrency
        self._getfile_in_flight = 0
        self._getfile_permit_event = asyncio.Event()
        self._getfile_permit_event.set()
        self._getfile_lock = asyncio.Lock()
        self._dynamic_interval = self._getfile_min_interval
        self._getfile_cooldown_until = 0.0
        self._last_getfile_dispatch = None
        self._last_getfile_time = 0.0
        self._clean_streak = 0
        self._interval_healthy_ready = False
        self._last_aimd_log_time = 0.0
        self._dc_states.clear()
        self.reset_transport_stats()

    def install_session_interceptor(self):
        """
        Installs an in-memory runtime interceptor on Session.send (and Session.invoke fallback).
        Intercepting Session.send ensures every upload.GetFile wire attempt — including retries
        inside Session._invoke — passes through the per-DC AIMD controller so FloodWait and server
        disconnects are observed before Pyrogram/wzgram swallows and retries them, without
        double-sleeping. Upload parts (SaveFilePart / SaveBigFilePart) bypass completely.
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
            has_send = callable(getattr(session_cls, "send", None))

            if has_send and not hasattr(session_cls, "_unpatched_send"):
                orig_send = session_cls.send
                session_cls._unpatched_send = orig_send

                async def _intercepted_send(self_sess, data, *args, _orig=orig_send, **kwargs):
                    target_send = getattr(type(self_sess), "_unpatched_send", _orig)
                    gate_ref._refresh_session_last_used(self_sess)
                    if not _in_getfile_gate.get() and _is_getfile_query(data):
                        token = _in_getfile_gate.set(True)
                        sess_dc = int(getattr(self_sess, "dc_id", 0) or 0)
                        try:
                            return await gate_ref._execute_getfile_rpc(
                                target_send, self_sess, data, *args, dc_id=sess_dc, **kwargs
                            )
                        finally:
                            _in_getfile_gate.reset(token)
                    return await target_send(self_sess, data, *args, **kwargs)

                session_cls.send = _intercepted_send

            if callable(getattr(session_cls, "invoke", None)) and not hasattr(session_cls, "_unpatched_invoke"):
                orig_invoke = session_cls.invoke
                session_cls._unpatched_invoke = orig_invoke

                async def _intercepted_invoke(self_sess, query, *args, _orig=orig_invoke, **kwargs):
                    target_invoke = getattr(type(self_sess), "_unpatched_invoke", _orig)
                    gate_ref._refresh_session_last_used(self_sess)
                    # When Session.send is patched on this class, each wire attempt is gated
                    # at Session.send so Session._invoke retries see updated AIMD cooldown/limits.
                    if hasattr(type(self_sess), "_unpatched_send"):
                        return await target_invoke(self_sess, query, *args, **kwargs)
                    if not _in_getfile_gate.get() and _is_getfile_query(query):
                        token = _in_getfile_gate.set(True)
                        sess_dc = int(getattr(self_sess, "dc_id", 0) or 0)
                        try:
                            return await gate_ref._execute_getfile_rpc(
                                target_invoke, self_sess, query, *args, dc_id=sess_dc, **kwargs
                            )
                        finally:
                            _in_getfile_gate.reset(token)
                    return await target_invoke(self_sess, query, *args, **kwargs)

                session_cls.invoke = _intercepted_invoke

        clients_to_patch = []
        for mod_name in ("pyrogram.client", "pyrogram", "wzgram.client", "wzgram"):
            try:
                mod_obj = __import__(mod_name, fromlist=["Client"])
                c_cls = getattr(mod_obj, "Client", None)
                if c_cls is not None and c_cls not in clients_to_patch:
                    clients_to_patch.append(c_cls)
            except (ImportError, AttributeError):
                pass

        for client_cls in clients_to_patch:
            if callable(getattr(client_cls, "reap_media_sessions", None)) and not hasattr(
                client_cls, "_unpatched_reap_media_sessions"
            ):
                orig_reap = client_cls.reap_media_sessions
                client_cls._unpatched_reap_media_sessions = orig_reap

                async def _intercepted_reap_media_sessions(
                    self_client, *args, _orig=orig_reap, **kwargs
                ):
                    target_reap = getattr(type(self_client), "_unpatched_reap_media_sessions", _orig)
                    now_mono = time.monotonic()
                    demand = getattr(self_client, "_media_pool_demand", None)
                    pools = getattr(self_client, "media_session_pools", None)
                    media_sessions = getattr(self_client, "media_sessions", None)

                    if isinstance(demand, dict):
                        for dc_id, dc_demand in list(demand.items()):
                            try:
                                active_cnt = int(dc_demand or 0)
                            except (TypeError, ValueError):
                                active_cnt = 0
                            if active_cnt <= 0:
                                continue
                            if isinstance(pools, dict):
                                for sess in pools.get(dc_id) or ():
                                    gate_ref._refresh_session_last_used(sess, now_mono)
                            if isinstance(media_sessions, dict):
                                ms = media_sessions.get(dc_id)
                                if isinstance(ms, (list, tuple, set)):
                                    for sess in ms:
                                        gate_ref._refresh_session_last_used(sess, now_mono)
                                else:
                                    gate_ref._refresh_session_last_used(ms, now_mono)

                    if getattr(gate_ref, "_active_downloads", 0) > 0 and isinstance(pools, dict):
                        for sess_seq in list(pools.values()):
                            for sess in sess_seq or ():
                                gate_ref._refresh_session_last_used(sess, now_mono)

                    return await target_reap(self_client, *args, **kwargs)

                client_cls.reap_media_sessions = _intercepted_reap_media_sessions

        self._interceptor_installed = True
        LOGS.info("[TelegramMediaGate] Session AIMD interceptor installed for upload.GetFile")

    def uninstall_session_interceptor(self):
        """Restores original Session.send, Session.invoke, and Client.reap_media_sessions methods."""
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
            if hasattr(session_cls, "_unpatched_send"):
                session_cls.send = session_cls._unpatched_send
                delattr(session_cls, "_unpatched_send")
            if hasattr(session_cls, "_unpatched_invoke"):
                session_cls.invoke = session_cls._unpatched_invoke
                delattr(session_cls, "_unpatched_invoke")

        clients_to_unpatch = []
        for mod_name in ("pyrogram.client", "pyrogram", "wzgram.client", "wzgram"):
            try:
                mod_obj = __import__(mod_name, fromlist=["Client"])
                c_cls = getattr(mod_obj, "Client", None)
                if c_cls is not None and c_cls not in clients_to_unpatch:
                    clients_to_unpatch.append(c_cls)
            except (ImportError, AttributeError):
                pass

        for client_cls in clients_to_unpatch:
            if hasattr(client_cls, "_unpatched_reap_media_sessions"):
                client_cls.reap_media_sessions = client_cls._unpatched_reap_media_sessions
                delattr(client_cls, "_unpatched_reap_media_sessions")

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
                            already_counted = (
                                gate_ref._interceptor_installed
                                and "GetFile" in query_name
                                and (now - gate_ref._last_intercepted_fw_mono) < 0.25
                            )
                            if not already_counted:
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

        for logger_name in (
            "pyrogram.session.session",
            "wzgram.session.session",
            "pyrogram.client",
            "wzgram.client",
            "pyrogram",
        ):
            target_logger = logging.getLogger(logger_name)
            if not any(isinstance(f, _TransportFilter) for f in target_logger.filters):
                target_logger.addFilter(_TransportFilter())


class TelegramProgressPublisher:
    """
    Decoupled progress publishing coordinator.
    Collects real-time progress updates from encoders, downloaders, and uploaders,
    buffers the latest state in-memory, and publishes to Telegram at a controlled,
    throttled rate (default every 30.0s), completely dropping intermediate states.
    Guarantees delivery of the initial start and final 100% completion/failure messages.
    """

    def __init__(
        self,
        gate: "TelegramGate",
        interval: float | None = None,
        min_percent_diff: float | None = None,
    ):
        self.gate = gate
        self._interval = interval
        self._min_percent_diff = min_percent_diff
        self._states: dict[Any, dict[str, Any]] = {}
        self._cancelled_keys: dict[Any, float] = {}
        self._lock = asyncio.Lock()

    @property
    def interval(self) -> float:
        if self._interval is not None:
            return self._interval
        return getattr(self.gate, "_progress_min_interval", 30.0)

    @interval.setter
    def interval(self, val: float):
        self._interval = float(val)

    @property
    def min_percent_diff(self) -> float:
        if self._min_percent_diff is not None:
            return self._min_percent_diff
        return getattr(self.gate, "_min_percent_diff", 1.0)

    @min_percent_diff.setter
    def min_percent_diff(self, val: float):
        self._min_percent_diff = float(val)

    def _get_key(self, message: Any, job_id: str | None = None) -> Any:
        if job_id:
            return str(job_id)
        if message:
            c_id, m_id = _extract_target_key_ids(message)
            if c_id is not None and m_id is not None:
                return (c_id, m_id)
            return id(message)
        return "default"

    def _evict_stale_states_locked(self):
        max_size = getattr(self.gate, "_max_cache_size", MAX_CACHE_SIZE)
        if len(self._cancelled_keys) > max_size:
            excess = len(self._cancelled_keys) - max_size
            for k in list(self._cancelled_keys.keys())[:excess]:
                self._cancelled_keys.pop(k, None)
        if len(self._states) <= max_size:
            return
        for k in list(self._states.keys()):
            if len(self._states) <= max_size:
                break
            entry = self._states.get(k)
            if entry is not None:
                task = entry.get("delayed_task")
                if task is None or task.done():
                    self._states.pop(k, None)

    async def report_progress(
        self,
        message: Any,
        text: str,
        buttons: Any = None,
        percentage: float | None = None,
        is_final: bool = False,
        force: bool = False,
        priority: int = PRIORITY_P3_PROGRESS,
        job_id: str | None = None,
        **kwargs: Any,
    ) -> Any | None:
        key = self._get_key(message, job_id)
        now = time.monotonic()

        async with self._lock:
            if not is_final and not force and key in self._cancelled_keys:
                return None
            if is_final or force:
                self._cancelled_keys.pop(key, None)
            if key not in self._states:
                self._evict_stale_states_locked()
                self._states[key] = {
                    "last_publish_time": 0.0,
                    "last_text": None,
                    "last_percent": None,
                    "latest_payload": None,
                    "delayed_task": None,
                    "cancelled": False,
                    "in_flight": False,
                    "seq": 0,
                    "lock": asyncio.Lock(),
                }
            st = self._states[key]

        if percentage is None:
            percentage = _extract_percentage(text)

        key_lock = st["lock"]
        action = None
        my_seq = 0
        async with key_lock:
            if st["cancelled"] and not is_final and not force:
                return None

            if is_final or force or priority <= PRIORITY_P1_IMPORTANT:
                st["seq"] += 1
                my_seq = st["seq"]
                if st["delayed_task"] and not st["delayed_task"].done():
                    st["delayed_task"].cancel()
                st["delayed_task"] = None
                st["latest_payload"] = None
                action = "final"
            elif st["last_text"] and _normalize_text(st["last_text"]) == _normalize_text(text) or (
                percentage is not None
                and st["last_percent"] is not None
                and abs(percentage - st["last_percent"]) < self.min_percent_diff
                and (now - st["last_publish_time"] < self.interval)
            ):
                self.gate._stats["message_edits_skipped"] += 1
                self.gate._stats["requests_coalesced"] += 1
                self.gate._stats["coalesced_edits"] += 1
                self.gate._stats["progress_updates_dropped"] += 1
                return None
            else:
                time_since_last = now - st["last_publish_time"]
                if (
                    not st.get("in_flight")
                    and (st["last_publish_time"] == 0.0 or time_since_last >= self.interval)
                    and not st["delayed_task"]
                ):
                    st["seq"] += 1
                    my_seq = st["seq"]
                    st["in_flight"] = True
                    action = "immediate"
                else:
                    if st["latest_payload"] is not None:
                        self.gate._stats["progress_updates_dropped"] += 1
                        self.gate._stats["requests_coalesced"] += 1
                    st["latest_payload"] = {
                        "message": message,
                        "text": text,
                        "buttons": buttons,
                        "percentage": percentage,
                        "priority": priority,
                        "kwargs": kwargs,
                        "seq": st["seq"] + 1,
                    }
                    if st["delayed_task"] is None or st["delayed_task"].done():
                        delay = max(0.1, self.interval - time_since_last)
                        from .bot_utils import track_background_task

                        st["delayed_task"] = track_background_task(
                            self._dispatch_delayed(key, delay, expected_seq=st["seq"])
                        )
                    return None

        if action == "final":
            try:
                res = await self.gate.safe_edit_message(
                    message,
                    text,
                    buttons=buttons,
                    min_interval=0.0,
                    force=True,
                    priority=min(priority, PRIORITY_P1_IMPORTANT) if is_final else priority,
                    **kwargs,
                )
                async with key_lock:
                    if st["seq"] == my_seq:
                        st["last_publish_time"] = time.monotonic()
                        st["last_text"] = text
                        st["last_percent"] = percentage
                return res
            finally:
                if is_final:
                    async with self._lock:
                        if self._states.get(key) is st and not st.get("delayed_task"):
                            self._states.pop(key, None)

        # Immediate non-final publish
        res = None
        try:
            res = await self.gate.safe_edit_message(
                message,
                text,
                buttons=buttons,
                min_interval=self.interval,
                force=False,
                priority=priority,
                **kwargs,
            )
        finally:
            async with key_lock:
                st["in_flight"] = False
                if res is not None and not st["cancelled"] and st["seq"] == my_seq:
                    st["last_publish_time"] = time.monotonic()
                    st["last_text"] = text
                    st["last_percent"] = percentage
        return res

    async def _dispatch_delayed(self, key: Any, delay: float, expected_seq: int | None = None):
        try:
            await asyncio.sleep(delay)
            st = self._states.get(key)
            if not st:
                return
            async with st["lock"]:
                if st["cancelled"]:
                    return
                if expected_seq is not None and st["seq"] != expected_seq:
                    return
                payload = st.get("latest_payload")
                st["latest_payload"] = None
                st["delayed_task"] = None
                if not payload:
                    return
                st["seq"] += 1
                my_seq = st["seq"]

            res = await self.gate.safe_edit_message(
                payload["message"],
                payload["text"],
                buttons=payload["buttons"],
                min_interval=self.interval,
                force=False,
                priority=payload["priority"],
                **payload["kwargs"],
            )
            if res is not None:
                async with st["lock"]:
                    if not st["cancelled"] and st["seq"] == my_seq:
                        st["last_publish_time"] = time.monotonic()
                        st["last_text"] = payload["text"]
                        st["last_percent"] = payload["percentage"]
        except asyncio.CancelledError:
            pass
        except Exception as e:
            LOGS.debug(f"[TelegramProgressPublisher] delayed publish error: {e}")

    def cancel_job(self, key: Any):
        str_key = str(key)
        st = self._states.pop(str_key, None)
        if st is None:
            st = self._states.pop(key, None)
        if st:
            st["cancelled"] = True
            st["seq"] += 1
            if st["delayed_task"] and not st["delayed_task"].done():
                st["delayed_task"].cancel()
                st["delayed_task"] = None
            st["latest_payload"] = None
        now = time.monotonic()
        self._cancelled_keys[str_key] = now
        self._cancelled_keys[key] = now
        self._evict_stale_states_locked()

    def cancel_message(self, message: Any):
        key = self._get_key(message)
        self.cancel_job(key)

    def reset(self):
        for st in self._states.values():
            if st.get("delayed_task") and not st["delayed_task"].done():
                st["delayed_task"].cancel()
        self._states.clear()
        self._cancelled_keys.clear()


def _resolve_edit_callable(message: Any) -> Any:
    """Resolve the edit method on a Message or CallbackQuery across Telethon and Pyrogram/wzgram."""
    inner_msg = _extract_inner_message(message)
    if inner_msg is not None and (
        _is_callback_query(message)
        or not (
            getattr(message, "edit", None)
            or getattr(message, "edit_text", None)
            or getattr(message, "edit_message_text", None)
        )
    ):
        try:
            inst_dict = object.__getattribute__(message, "__dict__")
        except AttributeError:
            inst_dict = {}
        for attr in ("edit", "edit_text", "edit_message_text"):
            if inst_dict.get(attr) is not None:
                return inst_dict[attr]

        try:
            inner_dict = object.__getattribute__(inner_msg, "__dict__")
        except AttributeError:
            inner_dict = {}
        inner_has_explicit_edit = any(inner_dict.get(attr) is not None for attr in ("edit", "edit_text"))
        try:
            inner_has_client = getattr(inner_msg, "_client", None) is not None or getattr(inner_msg, "client", None) is not None
        except AttributeError:
            inner_has_client = getattr(inner_msg, "_client", None) is not None
        try:
            outer_has_client = getattr(message, "_client", None) is not None or getattr(message, "client", None) is not None
        except AttributeError:
            outer_has_client = getattr(message, "_client", None) is not None
        if inner_has_explicit_edit or inner_has_client or not outer_has_client:
            inner_edit = (
                getattr(inner_msg, "edit", None)
                or getattr(inner_msg, "edit_text", None)
                or getattr(inner_msg, "edit_message_text", None)
            )
            if inner_edit is not None:
                return inner_edit

    return (
        getattr(message, "edit", None)
        or getattr(message, "edit_text", None)
        or getattr(message, "edit_message_text", None)
    )


class TelegramGate:
    """
    Lightweight concurrency, centralized request pacer, and FloodWait coordinator
    for Telegram API operations.
    Maintains separate cooldown tracking for edit vs general RPCs to ensure a long
    FloodWait on message edits never blocks essential bot operations or local workers.
    Enforces smooth inter-request spacing and adaptive FloodWait backoff.
    """

    PRIORITY_CRITICAL = PRIORITY_CRITICAL
    PRIORITY_P0_CRITICAL = PRIORITY_P0_CRITICAL
    PRIORITY_IMPORTANT = PRIORITY_IMPORTANT
    PRIORITY_P1_IMPORTANT = PRIORITY_P1_IMPORTANT
    PRIORITY_HIGH = PRIORITY_HIGH
    PRIORITY_NORMAL = PRIORITY_NORMAL
    PRIORITY_P2_NORMAL = PRIORITY_P2_NORMAL
    PRIORITY_PROGRESS = PRIORITY_PROGRESS
    PRIORITY_P3_PROGRESS = PRIORITY_P3_PROGRESS
    PRIORITY_LOW = PRIORITY_LOW

    def __init__(
        self,
        max_concurrent: int = 2,
        min_interval: float | None = None,
        jitter: float | None = None,
        burst_limit: int | None = None,
        recovery_quiet_period: float = 30.0,
        edit_min_interval: float | None = None,
        progress_min_interval: float | None = None,
        min_percent_diff: float | None = None,
    ):
        self._max_concurrent = max_concurrent
        self._semaphore = asyncio.Semaphore(max_concurrent)
        self._media_group_semaphore = asyncio.Semaphore(1)
        self.media_gate = TelegramMediaGate()

        # 1. Pacing configuration with environment fallback and safety bounds
        if min_interval is None:
            env_val = os.environ.get("TELEGRAM_CONTROL_MIN_INTERVAL") or os.environ.get("TELEGRAM_MIN_REQUEST_INTERVAL")
            if env_val is not None:
                try:
                    self._baseline_interval = float(env_val)
                except (ValueError, TypeError):
                    self._baseline_interval = 2.0
            else:
                self._baseline_interval = 2.0
        else:
            self._baseline_interval = float(min_interval)

        if jitter is None:
            env_val = os.environ.get("TELEGRAM_CONTROL_JITTER") or os.environ.get("TELEGRAM_REQUEST_JITTER")
            if env_val is not None:
                try:
                    self._jitter = float(env_val)
                except (ValueError, TypeError):
                    self._jitter = 0.25
            else:
                self._jitter = 0.25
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

        if edit_min_interval is None:
            if min_interval == 0.0:
                self._edit_min_interval = 0.0
            else:
                env_val = os.environ.get("TELEGRAM_MESSAGE_EDIT_MIN_INTERVAL")
                self._edit_min_interval = float(env_val) if env_val is not None else 30.0
        else:
            self._edit_min_interval = float(edit_min_interval)

        if progress_min_interval is None:
            if min_interval == 0.0:
                self._progress_min_interval = 0.0
            else:
                env_val = os.environ.get("TELEGRAM_PROGRESS_MIN_INTERVAL") or os.environ.get("PROGRESS_UPDATE_INTERVAL")
                self._progress_min_interval = float(env_val) if env_val is not None else 30.0
        else:
            self._progress_min_interval = float(progress_min_interval)

        if min_percent_diff is None:
            env_val = os.environ.get("PROGRESS_MIN_PERCENT_DIFF")
            self._min_percent_diff = float(env_val) if env_val is not None else 1.0
        else:
            self._min_percent_diff = float(min_percent_diff)

        self._baseline_interval = max(0.0, min(30.0, self._baseline_interval))
        self._jitter = max(0.0, min(5.0, self._jitter))
        self._burst_limit = max(1, min(10, self._burst_limit))
        self._edit_min_interval = max(0.0, min(120.0, self._edit_min_interval))
        self._progress_min_interval = max(0.0, min(120.0, self._progress_min_interval))
        self._min_percent_diff = max(0.0, min(50.0, self._min_percent_diff))

        self._current_interval = self._baseline_interval
        self._recovery_quiet_period = recovery_quiet_period

        # 2. Pacer state
        self._pacer_lock = asyncio.Lock()
        self._next_allowed_time = 0.0
        self._last_request_time = 0.0
        self._last_dispatch_time = float("-inf")
        self._last_flood_time = 0.0
        self._flood_count = 0

        # 3. FloodWait tracking state
        self._flood_wait_until = 0.0
        self._method_flood_until: dict[str, float] = {}
        self._message_flood_until: dict[tuple[int, int], float] = {}
        self._flood_lock = asyncio.Lock()
        self._flood_storm_timestamps: deque = deque(maxlen=32)
        self._flood_storm_until = 0.0
        self._flood_storm_logged_active = False
        self._storm_activations = 0

        # 4. Entity and message caches
        self._user_cache: dict[int, tuple[float, Any]] = {}
        self._me_cache: dict[str, tuple[float, Any]] = {}
        self._message_states: dict[tuple[int, int], dict[str, Any]] = {}

        # 5. Logging throttles
        self._last_flood_log_time = 0.0
        self._last_skip_log_time = 0.0
        self._last_pause_log_time = 0.0
        self._max_flood_sleep = MAX_FLOOD_SLEEP
        self._max_cache_size = MAX_CACHE_SIZE

        # 6. Unified Diagnostic & Telemetry metrics
        self._stats = {
            "total_requests": 0,
            "requests_total": 0,
            "delayed_requests": 0,
            "requests_delayed": 0,
            "throttled_requests": 0,
            "coalesced_edits": 0,
            "requests_coalesced": 0,
            "progress_updates_dropped": 0,
            "message_edits_skipped": 0,
            "flood_waits_recorded": 0,
            "floodwait_events": 0,
            "floodwait_total_wait": 0.0,
            "user_cache_hits": 0,
            "me_cache_hits": 0,
            "paced_requests": 0,
        }

        # 7. Decoupled Progress Publisher
        self.progress_publisher = TelegramProgressPublisher(self)

    def configure(
        self,
        min_interval: float | None = None,
        jitter: float | None = None,
        burst_limit: int | None = None,
        recovery_quiet_period: float | None = None,
        edit_min_interval: float | None = None,
        progress_min_interval: float | None = None,
        min_percent_diff: float | None = None,
        download_concurrency: int | None = None,
        upload_concurrency: int | None = None,
        getfile_concurrency: int | None = None,
        getfile_min_interval: float | None = None,
        getfile_adaptive: bool | None = None,
        getfile_max_interval: float | None = None,
        getfile_recovery_streak: int | None = None,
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
        if edit_min_interval is not None:
            self._edit_min_interval = max(0.0, min(120.0, float(edit_min_interval)))
        if progress_min_interval is not None:
            self._progress_min_interval = max(0.0, min(120.0, float(progress_min_interval)))
            self.progress_publisher.interval = self._progress_min_interval
        if min_percent_diff is not None:
            self._min_percent_diff = max(0.0, min(50.0, float(min_percent_diff)))
            self.progress_publisher.min_percent_diff = self._min_percent_diff
        if any(
            x is not None
            for x in (
                download_concurrency,
                upload_concurrency,
                getfile_concurrency,
                getfile_min_interval,
                getfile_adaptive,
                getfile_max_interval,
                getfile_recovery_streak,
            )
        ):
            self.media_gate.configure(
                download_concurrency=download_concurrency,
                upload_concurrency=upload_concurrency,
                getfile_concurrency=getfile_concurrency,
                getfile_min_interval=getfile_min_interval,
                getfile_adaptive=getfile_adaptive,
                getfile_max_interval=getfile_max_interval,
                getfile_recovery_streak=getfile_recovery_streak,
            )

    @asynccontextmanager
    async def media_download_slot(
        self,
        *,
        is_prefetch: bool = False,
        cancel_prefetch_cb: Callable[[], Any] | None = None,
    ):
        """Context manager to acquire a bounded Telegram media download slot."""
        async with self.media_gate.download_slot(
            is_prefetch=is_prefetch, cancel_prefetch_cb=cancel_prefetch_cb
        ):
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

    def get_stats(self) -> dict[str, Any]:
        """Returns diagnostic metrics for Telegram API traffic."""
        return dict(self._stats)

    def get_telemetry(self) -> dict[str, Any]:
        """Returns unified telemetry dictionary."""
        return dict(self._stats)

    def reset_stats(self):
        """Reset telemetry and diagnostic counters."""
        for k in self._stats:
            self._stats[k] = 0.0 if isinstance(self._stats[k], float) else 0

    def get_health_status(self) -> dict[str, Any]:
        """Returns runtime health metrics for monitoring and liveness checks."""
        now = time.monotonic()
        storm = self.get_flood_storm_status(now=now)
        return {
            "global_flood_wait_remaining": max(0.0, self._flood_wait_until - now),
            "edit_flood_wait_remaining": max(0.0, self._method_flood_until.get("edit", 0.0) - now),
            "active_callers": self._max_concurrent - self._semaphore._value,
            "current_interval": self._current_interval,
            "baseline_interval": self._baseline_interval,
            "edit_min_interval": self._edit_min_interval,
            "progress_min_interval": self._progress_min_interval,
            "min_percent_diff": self._min_percent_diff,
            "flood_storm": storm,
            "stats": dict(self._stats),
        }

    def is_flood_storm_active(self, *, now: float | None = None) -> bool:
        """Return True while the 15-minute low-chatter FloodWait storm cushion is active."""
        cur = time.monotonic() if now is None else float(now)
        if self._flood_storm_until > cur:
            return True
        if self._flood_storm_logged_active:
            self._flood_storm_logged_active = False
            LOGS.info(
                "[tg_gate] FloodWait storm 15m low-chatter cushion expired; resuming normal edit cadence"
            )
        return False

    def get_flood_storm_status(self, *, now: float | None = None) -> dict[str, Any]:
        """Return diagnostic summary of the rolling FloodWait storm cushion."""
        cur = time.monotonic() if now is None else float(now)
        active = self.is_flood_storm_active(now=cur)
        cutoff = cur - FLOOD_STORM_WINDOW_S
        recent_cnt = sum(1 for ts in self._flood_storm_timestamps if ts >= cutoff)
        return {
            "active": active,
            "remaining_s": max(0.0, self._flood_storm_until - cur) if active else 0.0,
            "recent_events": recent_cnt,
            "activations": int(self._storm_activations),
        }

    def reset(self):
        """Reset internal floodwait cooldowns, message states, pacer, entity caches, and progress publisher."""
        self._flood_wait_until = 0.0
        self._method_flood_until.clear()
        self._message_flood_until.clear()
        self._flood_storm_timestamps.clear()
        self._flood_storm_until = 0.0
        self._flood_storm_logged_active = False
        self._storm_activations = 0
        self._user_cache.clear()
        self._me_cache.clear()
        self._message_states.clear()
        self._current_interval = self._baseline_interval
        self._flood_count = 0
        self._last_flood_time = 0.0
        self._next_allowed_time = 0.0
        self._last_request_time = 0.0
        self._last_dispatch_time = float("-inf")
        self._last_flood_log_time = 0.0
        self._last_skip_log_time = 0.0
        self._last_pause_log_time = 0.0
        self.progress_publisher.reset()
        self.media_gate.reset()

    def get_flood_wait_remaining(
        self,
        method: str | None = None,
        chat_id: int | None = None,
        msg_id: int | None = None,
    ) -> float:
        """
        Returns the number of seconds remaining in active FloodWait cooldown.
        If a method category (e.g. 'edit') is provided, inspects scoped cooldowns.
        """
        now = time.monotonic()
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
        method: str | None = None,
        chat_id: int | None = None,
        msg_id: int | None = None,
    ) -> bool:
        """Returns True if there is an active FloodWait cooldown for the given scope."""
        return self.get_flood_wait_remaining(method=method, chat_id=chat_id, msg_id=msg_id) > 0

    async def record_flood_wait(
        self,
        seconds: float,
        method: str = "unknown",
        chat_id: int | None = None,
        msg_id: int | None = None,
    ):
        """
        Record a FloodWait duration and coordinate scoped cooldown + adaptive backoff.
        Scoping rule: An edit FloodWait applies strictly to edit operations and specific
        messages, preventing it from halting unrelated commands or background workers.
        """
        if seconds <= 0:
            return
        cat = _categorize_method(None, method)
        self._stats["flood_waits_recorded"] += 1
        self._stats["floodwait_events"] += 1
        self._stats["floodwait_total_wait"] += float(seconds)
        mono_now = time.monotonic()

        # Adaptive control-plane backoff escalation (skip for media-plane waits):
        # baseline -> 2.0x after 1st FloodWait -> 3.5x after 2nd -> up to 5x max (capped at 5.0s)
        if cat != "media":
            self._last_flood_time = mono_now
            self._flood_count += 1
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

            # Rolling FloodWait Storm detection (#19): >= 5 events in 600s -> 900s low-chatter cushion
            self._flood_storm_timestamps.append(mono_now)
            storm_cutoff = mono_now - FLOOD_STORM_WINDOW_S
            while self._flood_storm_timestamps and self._flood_storm_timestamps[0] < storm_cutoff:
                self._flood_storm_timestamps.popleft()
            if len(self._flood_storm_timestamps) >= FLOOD_STORM_THRESHOLD:
                was_active = self.is_flood_storm_active(now=mono_now)
                self._flood_storm_until = max(self._flood_storm_until, mono_now + FLOOD_STORM_CUSHION_S)
                if not was_active:
                    self._flood_storm_logged_active = True
                    self._storm_activations += 1
                    LOGS.warning(
                        f"[tg_gate] FloodWait storm detected ({len(self._flood_storm_timestamps)} events "
                        f"in {int(FLOOD_STORM_WINDOW_S)}s); entering 15m low-chatter cushion"
                    )
                    try:
                        from bot.config import _bot

                        rs = getattr(_bot, "run_session", None)
                        if isinstance(rs, dict):
                            rs["storm_events_count"] = int(rs.get("storm_events_count") or 0) + 1
                    except Exception:
                        pass

        # Cooldown duration with safety jitter margin:
        safety_jitter = (seconds * 0.1) if seconds < 1.0 else max(0.5, min(seconds * 0.1, 2.0))
        target = mono_now + seconds + safety_jitter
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
            elif cat == "media":
                if target > self._method_flood_until.get("media", 0.0):
                    self._method_flood_until["media"] = target
            elif cat in ("send", "delete", "callback"):
                if target > self._method_flood_until.get(cat, 0.0):
                    self._method_flood_until[cat] = target
                if c_id is not None and cat == "send":
                    chat_key = (c_id, 0)
                    if target > self._message_flood_until.get(chat_key, 0.0):
                        self._message_flood_until[chat_key] = target
            else:
                self._flood_wait_until = max(self._flood_wait_until, target)

            # Bound cache size (prune expired, then evict oldest if still above cap)
            if len(self._message_flood_until) > self._max_cache_size:
                self._message_flood_until = {k: v for k, v in self._message_flood_until.items() if v > mono_now}
                while len(self._message_flood_until) > self._max_cache_size:
                    oldest_k = min(self._message_flood_until, key=self._message_flood_until.get)
                    self._message_flood_until.pop(oldest_k, None)

            if mono_now - self._last_flood_log_time >= 5.0:
                self._last_flood_log_time = mono_now
                LOGS.warning(f"[TelegramPacer] FloodWait scoped to {cat}: {seconds:.0f}s (method={method})")

    def _minimum_dispatch_spacing(self, priority: int) -> float:
        interval = self._current_interval
        if interval <= 0:
            return 0.0
        if priority <= PRIORITY_CRITICAL:
            interval = min(interval, max(0.05, self._baseline_interval * 0.1))
        elif priority <= PRIORITY_IMPORTANT:
            interval = min(interval, max(0.2, self._baseline_interval * 0.5))
        # Keep the shortest interval already permitted by the jitter policy.
        return max(0.05, interval - self._jitter)

    async def _acquire_pacing_slot(
        self,
        priority: int = PRIORITY_NORMAL,
        max_wait: float | None = None,
    ) -> bool:
        """
        Acquires a pacing slot for control-plane requests.
        Enforces minimum spacing, randomized jitter, priority preemption, and backoff decay.
        Returns True if allowed to proceed, False if dropped due to staleness (PRIORITY_LOW).
        """
        if self._current_interval <= 0:
            return True

        now = time.monotonic()
        async with self._pacer_lock:
            # Check for adaptive backoff recovery after quiet period (at most once per quiet window)
            if self._flood_count > 0 and (now - self._last_flood_time > self._recovery_quiet_period):
                old_interval = self._current_interval
                self._current_interval = max(self._baseline_interval, self._current_interval * 0.7)
                self._last_flood_time = now
                if self._current_interval <= self._baseline_interval * 1.05:
                    self._current_interval = self._baseline_interval
                    self._flood_count = 0
                    LOGS.debug(f"[TelegramPacer] recovered to baseline pacing ({self._baseline_interval:.2f}s)")
                else:
                    LOGS.debug(
                        f"[TelegramPacer] adaptive backoff decaying: {old_interval:.2f}s -> {self._current_interval:.2f}s"
                    )

            effective_interval = self._current_interval
            if priority <= PRIORITY_CRITICAL:
                # Critical P0: minimal spacing and preempt normal backlog in _next_allowed_time
                effective_interval = min(effective_interval, max(0.05, self._baseline_interval * 0.1))
                jitter_val = random.uniform(-self._jitter, self._jitter) if self._jitter > 0 else 0.0
                spacing = max(0.05, effective_interval + jitter_val)
                target_time = (
                    max(now, self._last_request_time + effective_interval)
                    if self._last_request_time > 0.0
                    else now
                )
                wait_needed = target_time - now
                self._next_allowed_time = max(self._next_allowed_time, target_time + spacing)
            else:
                if priority <= PRIORITY_IMPORTANT:
                    # Important P1: reduced spacing to prevent user lag on key operations
                    effective_interval = min(effective_interval, max(0.2, self._baseline_interval * 0.5))

                # Apply small randomized jitter
                jitter_val = random.uniform(-self._jitter, self._jitter) if self._jitter > 0 else 0.0
                spacing = max(0.05, effective_interval + jitter_val)

                target_time = max(now, self._next_allowed_time)
                wait_needed = target_time - now

                # Stale low-priority drop check (P3 progress ticks)
                if priority >= PRIORITY_P3_PROGRESS:
                    effective_max_wait = max_wait if max_wait is not None else 0.0
                    if wait_needed > effective_max_wait:
                        self._stats["coalesced_edits"] += 1
                        self._stats["requests_coalesced"] += 1
                        self._stats["progress_updates_dropped"] += 1
                        return False

                # Reserve slot for next request race-safely
                self._next_allowed_time = target_time + spacing

        if wait_needed > 0:
            self._stats["delayed_requests"] += 1
            self._stats["requests_delayed"] += 1
            if wait_needed >= 1.5:
                LOGS.info(f"[TelegramPacer] control request delayed {wait_needed:.2f}s (priority={priority})")
            elif wait_needed >= 0.05:
                LOGS.debug(f"[TelegramPacer] control request delayed {wait_needed:.2f}s (priority={priority})")
            await asyncio.sleep(wait_needed)

        self._stats["paced_requests"] += 1
        return True

    async def wait_if_flooded(
        self,
        max_wait: float | None = None,
        method: str | None = None,
        chat_id: int | None = None,
        msg_id: int | None = None,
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
        effective_max = min(max_wait if max_wait is not None else float("inf"), self._max_flood_sleep)
        start_mono = time.monotonic()
        logged_pause = False

        while True:
            rem = self.get_flood_wait_remaining(method=method, chat_id=chat_id, msg_id=msg_id)
            if rem <= 0:
                return True

            if priority >= PRIORITY_P3_PROGRESS:
                self._stats["progress_updates_dropped"] += 1
                self._stats["requests_coalesced"] += 1
                return False

            if rem > effective_max:
                return False

            elapsed = time.monotonic() - start_mono
            # Allow negligible monotonic clock-tick residue after sleeping, but bail if a new
            # concurrent extension pushes total wait meaningfully beyond effective_max.
            if elapsed > 0 and (elapsed + rem) > (effective_max + 0.05):
                return False

            now = time.monotonic()
            if not logged_pause and (now - self._last_pause_log_time >= 15.0):
                self._last_pause_log_time = now
                LOGS.info(f"[telegram-gate] Pausing request for active FloodWait cooldown ({rem:.1f}s remaining)...")
            logged_pause = True
            before_sleep = time.monotonic()
            await asyncio.sleep(rem)
            slept = time.monotonic() - before_sleep
            # If asyncio.sleep is mocked with a no-op in tests (clock did not advance),
            # avoid busy-spinning in real wall-clock time.
            if rem > 0.02 and slept < min(0.005, rem * 0.25):
                return True

    async def execute(
        self,
        func: Callable[..., Any],
        *args: Any,
        max_retries: int = 3,
        max_wait: float | None = None,
        raise_on_flood: bool = True,
        semaphore: asyncio.Semaphore | None = None,
        priority: int = PRIORITY_NORMAL,
        chat_id: int | None = None,
        msg_id: int | None = None,
        **kwargs: Any,
    ) -> Any:
        """
        Execute a Telegram API callable through the concurrency semaphore, centralized pacer,
        and FloodWait gate.
        Automatically coordinates FloodWait responses and performs bounded retries.
        MEDIA PLANE calls (download_media, upload_file, etc.) bypass control-plane gating completely.
        """
        method_override = kwargs.pop("method", None)
        if method_override is not None and isinstance(method_override, str):
            method_name = method_override
        else:
            raw = getattr(func, "__name__", None) if func is not None else None
            if not isinstance(raw, str):
                raw = getattr(func, "_mock_name", None) or str(func or "")
            method_name = str(raw)
        cat = _categorize_method(func, method_name)
        has_media_payload = any(
            kwargs.get(k) is not None
            for k in (
                "file",
                "document",
                "video",
                "photo",
                "media",
                "audio",
                "animation",
                "voice",
                "video_note",
                "sticker",
            )
        )
        if cat == "send" and has_media_payload:
            cat = "media"
        kwargs = _maybe_inject_chat_id_kwarg(func, args, kwargs, chat_id)

        # Media plane transfers: route through bounded media semaphores (never gated by control pacer)
        if cat == "media":
            method_lower = (method_name or getattr(func, "__name__", "")).lower()
            if any(k in method_lower for k in ["download", "get_file"]):
                return await self.media_gate.execute_download(func, *args, **kwargs)
            is_upload = has_media_payload or any(
                k in method_lower
                for k in [
                    "upload",
                    "reply_video",
                    "reply_document",
                    "reply_photo",
                    "reply_audio",
                    "send_document",
                    "send_video",
                    "send_file",
                    "send_photo",
                    "send_audio",
                    "send_media",
                    "save_file",
                ]
            )
            if is_upload:
                max_attempts = max(1, int(max_retries))
                rpc_attempt = 0
                while rpc_attempt < max_attempts:
                    rpc_attempt += 1
                    try:
                        return await self.media_gate.execute_upload(func, *args, **kwargs)
                    except Exception as e:
                        if _is_floodwait_error(e):
                            wait_sec = _extract_floodwait_seconds(e)
                            await self.record_flood_wait(wait_sec, method="media", chat_id=chat_id, msg_id=msg_id)
                            if not raise_on_flood:
                                return None
                            if (max_wait is not None and wait_sec > max_wait) or wait_sec > self._max_flood_sleep:
                                raise
                            if rpc_attempt < max_attempts:
                                await asyncio.sleep(min(wait_sec, self._max_flood_sleep))
                                continue
                        raise
                return None
            else:
                pfunc = partial(func, *args, **kwargs)
                return await pfunc()

        if chat_id is None or msg_id is None:
            c_id, m_id = _resolve_target(func, args, kwargs)
            chat_id = chat_id if chat_id is not None else c_id
            msg_id = msg_id if msg_id is not None else m_id

        active_sem = semaphore or self._semaphore
        max_attempts = max(1, int(max_retries))
        rpc_attempt = 0
        cooldown_waits = 0
        max_cooldown_waits = 8
        pacing_reserved = False
        pacing_started = 0.0

        while rpc_attempt < max_attempts:
            # 1. Pre-semaphore check: avoid queueing or hoarding semaphore slots during FloodWait
            rem = self.get_flood_wait_remaining(method=cat, chat_id=chat_id, msg_id=msg_id)
            if rem > 0:
                pacing_reserved = False
                if priority >= PRIORITY_P3_PROGRESS or (max_wait is not None and rem > max_wait) or rem > self._max_flood_sleep:
                    self._stats["throttled_requests"] += 1
                    self._stats["requests_coalesced"] += 1
                    if priority >= PRIORITY_P3_PROGRESS:
                        self._stats["progress_updates_dropped"] += 1
                    if not raise_on_flood:
                        return None
                    _raise_flood_error(rem, func=func)
                    return None

                waited = await self.wait_if_flooded(
                    max_wait=max_wait, method=cat, chat_id=chat_id, msg_id=msg_id, priority=priority
                )
                if not waited:
                    self._stats["throttled_requests"] += 1
                    self._stats["requests_coalesced"] += 1
                    if priority >= PRIORITY_P3_PROGRESS:
                        self._stats["progress_updates_dropped"] += 1
                    if not raise_on_flood:
                        return None
                    rem_after = max(rem, self.get_flood_wait_remaining(method=cat, chat_id=chat_id, msg_id=msg_id))
                    _raise_flood_error(rem_after, func=func)
                    return None

            # 2. Control-Plane Request Pacing BEFORE acquiring concurrency semaphore
            if not pacing_reserved:
                pacing_started = time.monotonic()
                allowed = await self._acquire_pacing_slot(priority=priority, max_wait=max_wait)
                if not allowed:
                    self._stats["throttled_requests"] += 1
                    return None
                pacing_reserved = True

            wait_outside_sem = None
            dispatch_delay = 0.0
            rpc_exc = None
            async with active_sem:
                # 3. Fast in-semaphore FloodWait check (never sleep while holding active_sem)
                rem = self.get_flood_wait_remaining(method=cat, chat_id=chat_id, msg_id=msg_id)
                if rem > 0:
                    if priority >= PRIORITY_P3_PROGRESS or (max_wait is not None and rem > max_wait) or rem > self._max_flood_sleep:
                        self._stats["throttled_requests"] += 1
                        self._stats["requests_coalesced"] += 1
                        if priority >= PRIORITY_P3_PROGRESS:
                            self._stats["progress_updates_dropped"] += 1
                        if not raise_on_flood:
                            return None
                        _raise_flood_error(rem, func=func)
                        return None
                    wait_outside_sem = rem
                else:
                    now = time.monotonic()
                    dispatch_delay = self._last_dispatch_time + self._minimum_dispatch_spacing(priority) - now
                    if dispatch_delay <= 0:
                        self._last_dispatch_time = now
                        rpc_attempt += 1
                        self._stats["total_requests"] += 1
                        self._stats["requests_total"] += 1
                        pfunc = partial(func, *args, **kwargs)
                        try:
                            res = pfunc()
                            if asyncio.iscoroutine(res):
                                res = await res
                            return res
                        except Exception as e:
                            rpc_exc = e
                        finally:
                            self._last_request_time = time.monotonic()

            # Reserved slots can expire together while tasks wait for the
            # event loop or the semaphore. Space actual starts too, but let
            # go of the concurrency slot before sleeping.
            if dispatch_delay > 0:
                if priority >= PRIORITY_P3_PROGRESS:
                    budget = max_wait if max_wait is not None else 0.0
                    if time.monotonic() - pacing_started + dispatch_delay > budget:
                        self._stats["coalesced_edits"] += 1
                        self._stats["requests_coalesced"] += 1
                        self._stats["progress_updates_dropped"] += 1
                        self._stats["throttled_requests"] += 1
                        return None
                await asyncio.sleep(dispatch_delay)
                continue
            pacing_reserved = False

            if wait_outside_sem is not None:
                cooldown_waits += 1
                if cooldown_waits > max_cooldown_waits:
                    self._stats["throttled_requests"] += 1
                    self._stats["requests_coalesced"] += 1
                    if not raise_on_flood:
                        return None
                    _raise_flood_error(wait_outside_sem, func=func)
                    return None
                waited = await self.wait_if_flooded(
                    max_wait=max_wait, method=cat, chat_id=chat_id, msg_id=msg_id, priority=priority
                )
                if not waited:
                    self._stats["throttled_requests"] += 1
                    self._stats["requests_coalesced"] += 1
                    if priority >= PRIORITY_P3_PROGRESS:
                        self._stats["progress_updates_dropped"] += 1
                    if not raise_on_flood:
                        return None
                    rem_after = max(wait_outside_sem, self.get_flood_wait_remaining(method=cat, chat_id=chat_id, msg_id=msg_id))
                    _raise_flood_error(rem_after, func=func)
                    return None
                continue

            if rpc_exc is not None:
                e = rpc_exc
                # 1. Pyrogram / wzgram FloodWait & FloodPremiumWait
                pyro_flood_types = tuple(
                    c
                    for c in (
                        getattr(pyro_errors, "FloodWait", None) if pyro_errors else None,
                        getattr(pyro_errors, "FloodPremiumWait", None) if pyro_errors else None,
                    )
                    if c is not None
                )
                if pyro_flood_types and isinstance(e, pyro_flood_types):
                    raw_wait = getattr(e, "value", None)
                    wait_sec = float(raw_wait if raw_wait is not None else _extract_floodwait_seconds(e))
                    await self.record_flood_wait(wait_sec, method=method_name, chat_id=chat_id, msg_id=msg_id)
                    if not raise_on_flood:
                        return None
                    if (max_wait is not None and wait_sec > max_wait) or wait_sec > self._max_flood_sleep:
                        raise e
                    if rpc_attempt < max_attempts:
                        await asyncio.sleep(min(wait_sec, self._max_flood_sleep))
                        continue
                    raise e

                # 2. Telethon FloodWaitError
                if tele_errors and isinstance(e, tele_errors.FloodWaitError):
                    wait_sec = float(e.seconds)
                    await self.record_flood_wait(wait_sec, method=method_name, chat_id=chat_id, msg_id=msg_id)
                    if not raise_on_flood:
                        return None
                    if (max_wait is not None and wait_sec > max_wait) or wait_sec > self._max_flood_sleep:
                        raise e
                    if rpc_attempt < max_attempts:
                        await asyncio.sleep(min(wait_sec, self._max_flood_sleep))
                        continue
                    raise e

                # 3. Transient BadRequest / MessageNotModified
                if pyro_errors and (
                    (hasattr(pyro_errors, "MessageNotModified") and isinstance(e, pyro_errors.MessageNotModified))
                    or (isinstance(e, pyro_errors.BadRequest) and "MESSAGE_NOT_MODIFIED" in str(e).upper())
                ):
                    return None

                if tele_errors and isinstance(e, tele_errors.rpcerrorlist.MessageNotModifiedError):
                    return None

                # For all other exceptions, re-raise
                raise e

        return None

    async def execute_media_group(
        self,
        func: Callable[..., Any],
        *args: Any,
        chat_id: int | None = None,
        max_retries: int = 3,
        max_wait: float | None = None,
        raise_on_flood: bool = True,
        priority: int = PRIORITY_NORMAL,
        **kwargs: Any,
    ) -> Any:
        """
        Execute media group (album) uploads through a dedicated media-group gate.
        Protects against FloodWait and rate-limits concurrent album uploads without
        occupying or blocking the small control-plane semaphore slots.
        """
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
            **kwargs,
        )

    async def safe_edit_message(
        self,
        message: Any,
        text: str,
        buttons: Any = None,
        min_interval: float | None = None,
        force: bool = False,
        priority: int = PRIORITY_NORMAL,
        max_wait: float = 3.0,
        raise_on_flood: bool = False,
        **kwargs: Any,
    ) -> Any | None:
        """
        Safely edit a Telegram message with per-message spacing, deduplication, and coalescing.
        Guarantees that redundant edits are skipped and edits to the same message observe min_interval.
        """
        if not message:
            return None

        # Resolve edit method
        edit_func = kwargs.pop("edit_func", None)
        if edit_func is None:
            edit_func = _resolve_edit_callable(message)
        if not edit_func:
            return None

        c_id, m_id = _extract_target_key_ids(message)
        key = (c_id, m_id) if (c_id is not None and m_id is not None) else None

        is_cb = _is_callback_query(message)
        effective_min_interval = min_interval if min_interval is not None else (0.0 if is_cb else self._edit_min_interval)
        if not force and not is_cb and self.is_flood_storm_active():
            effective_min_interval = max(effective_min_interval, FLOOD_STORM_EDIT_MIN_INTERVAL)

        if key:
            if key not in self._message_states:
                if len(self._message_states) >= self._max_cache_size:
                    for old_k in list(self._message_states.keys()):
                        if len(self._message_states) < self._max_cache_size:
                            break
                        old_st = self._message_states.get(old_k)
                        if old_st is None or not old_st["lock"].locked():
                            self._message_states.pop(old_k, None)
                self._message_states[key] = {
                    "last_edit_time": 0.0,
                    "last_text": None,
                    "last_buttons": None,
                    "last_percent": None,
                    "lock": asyncio.Lock(),
                }
            state = self._message_states[key]

            for _ in range(2):
                sleep_needed = 0.0
                async with state["lock"]:
                    now = time.monotonic()
                    # Content deduplication check
                    norm_text = _normalize_text(text)
                    norm_last = _normalize_text(state["last_text"])
                    if not force and norm_last and norm_text == norm_last and state["last_buttons"] == buttons:
                        self._stats["coalesced_edits"] += 1
                        self._stats["requests_coalesced"] += 1
                        self._stats["message_edits_skipped"] += 1
                        return message

                    # Percentage-difference deduplication check
                    pct = _extract_percentage(text)
                    if (
                        not force
                        and pct is not None
                        and state["last_percent"] is not None
                        and abs(pct - state["last_percent"]) < self._min_percent_diff
                        and (now - state["last_edit_time"] < effective_min_interval)
                    ):
                        self._stats["coalesced_edits"] += 1
                        self._stats["requests_coalesced"] += 1
                        self._stats["message_edits_skipped"] += 1
                        self._stats["progress_updates_dropped"] += 1
                        return message

                    # Minimum spacing check
                    time_elapsed = now - state["last_edit_time"]
                    if not force and state["last_edit_time"] > 0.0 and (time_elapsed < effective_min_interval):
                        self._stats["coalesced_edits"] += 1
                        self._stats["requests_coalesced"] += 1
                        self._stats["message_edits_skipped"] += 1
                        if priority >= PRIORITY_P3_PROGRESS:
                            self._stats["progress_updates_dropped"] += 1
                            return None
                        wait_time = effective_min_interval - time_elapsed
                        if wait_time > max_wait:
                            return None
                        sleep_needed = wait_time
                    else:
                        call_args, edit_kwargs = _prepare_edit_call_kwargs(
                            message, text, buttons, edit_func, kwargs
                        )

                        res = await self.execute(
                            edit_func,
                            *call_args,
                            max_retries=1,
                            max_wait=max_wait,
                            raise_on_flood=raise_on_flood,
                            priority=priority,
                            chat_id=c_id,
                            msg_id=m_id,
                            method="edit",
                            **edit_kwargs,
                        )
                        if res is not None:
                            state["last_edit_time"] = time.monotonic()
                            state["last_text"] = text
                            state["last_buttons"] = buttons
                            state["last_percent"] = pct
                            return res
                        return None
                if sleep_needed > 0.0:
                    await asyncio.sleep(sleep_needed)
            return None
        else:
            call_args, edit_kwargs = _prepare_edit_call_kwargs(
                message, text, buttons, edit_func, kwargs
            )
            return await self.execute(
                edit_func,
                *call_args,
                max_retries=1,
                max_wait=max_wait,
                raise_on_flood=raise_on_flood,
                priority=priority,
                method="edit",
                **edit_kwargs,
            )

    async def publish_progress(
        self,
        message: Any,
        text: str,
        buttons: Any = None,
        percentage: float | None = None,
        is_final: bool = False,
        force: bool = False,
        priority: int = PRIORITY_P3_PROGRESS,
        job_id: str | None = None,
        **kwargs: Any,
    ) -> Any | None:
        """Publish progress through the decoupled progress coordinator."""
        return await self.progress_publisher.report_progress(
            message,
            text,
            buttons=buttons,
            percentage=percentage,
            is_final=is_final,
            force=force,
            priority=priority,
            job_id=job_id,
            **kwargs,
        )

    def cancel_progress(self, key_or_message: Any):
        """Cancels any pending progress update for a job or message."""
        if hasattr(key_or_message, "id") or hasattr(key_or_message, "chat_id") or hasattr(key_or_message, "chat"):
            self.progress_publisher.cancel_message(key_or_message)
        else:
            self.progress_publisher.cancel_job(key_or_message)

    async def send_status_message(
        self,
        chat_id: int,
        message: Any = None,
        text: str = "`Download Pending…`",
        max_wait: float = 5.0,
    ) -> Any | None:
        """
        Safely sends an optional status message without triggering FloodWait storms.
        If an active FloodWait cooldown exists or is encountered, records it and skips
        the status notification rather than crashing or stalling the media job.
        NEVER triggers an immediate fallback RPC upon FloodWait or failure.
        """
        # 1. Check if send FloodWait is active
        rem = self.get_flood_wait_remaining(method="send", chat_id=chat_id)
        if rem > 0:
            now = time.monotonic()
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
        now = time.monotonic()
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
        now = time.monotonic()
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
