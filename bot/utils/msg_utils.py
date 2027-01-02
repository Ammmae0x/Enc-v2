from bot.utils.file_io import file_io
import asyncio
import os
import uuid
from typing import Any

import pyrogram

from bot import *
from bot.config import _bot, conf
from bot.fun.emojis import enmoji, enmoji2
from bot.fun.quips import enquip3
from bot.fun.quotes import enquotes
from bot.others.exceptions import ArgumentParserError

from .bot_utils import get_pause_status, is_url, sync_to_async, track_background_task
from .log_utils import log, logger
from .os_utils import s_remove
from .tg_gate import _extract_inner_message, _is_callback_query, tg_gate
from .ui_utils import MAX_COPY_TEXT_LEN, ui_button


def _to_valid_id(val):
    """
    Converts val to a non-zero integer if valid.
    Safely rejects None, 0, boolean types, and MagicMock objects that synthesize __int__ -> 1.
    """
    if val is None:
        return None
    if hasattr(val, "_mock_name") or hasattr(val, "_spec_class"):
        return None
    if isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val if val != 0 else None
    if isinstance(val, str):
        val = val.strip()
        try:
            int_val = int(val)
            return int_val if int_val != 0 else None
        except (ValueError, TypeError):
            return None
    return None


def extract_chat_id(message, fallback=None):
    """
    Extracts the canonical integer chat ID from a Telegram Message object
    across Pyrogram, wzgram, Telethon, or dictionary/object structures.
    Does NOT return fake or default IDs (0, None, Mock synthesized 1, etc.).

    Resolution order:
      1. message.chat.id (Pyrogram / wzgram Message.chat -> Chat.id)
      2. message.chat_id (Telethon Message.chat_id / legacy wrappers)
      3. message.chat (if concrete integer or digit string)
      4. fallback (if valid non-zero integer or convertible string)
    """
    if message is not None:
        if isinstance(message, dict):
            chat_dict = message.get("chat")
            if isinstance(chat_dict, dict):
                c_id = _to_valid_id(chat_dict.get("id"))
                if c_id is not None:
                    return c_id
            c_id = _to_valid_id(message.get("chat_id") or message.get("chat"))
            if c_id is not None:
                return c_id
        else:
            chat_obj = getattr(message, "chat", None)
            if chat_obj is not None:
                c_id = _to_valid_id(getattr(chat_obj, "id", None))
                if c_id is not None:
                    return c_id
                c_id = _to_valid_id(chat_obj)
                if c_id is not None:
                    return c_id

            direct_cid = _to_valid_id(getattr(message, "chat_id", None))
            if direct_cid is not None:
                return direct_cid

            inner = _extract_inner_message(message)
            if inner is not None:
                return extract_chat_id(inner, fallback=fallback)

    return _to_valid_id(fallback)


def extract_message_id(message, fallback=None):
    """
    Extracts the canonical integer message ID from a Telegram Message or CallbackQuery object.
    Resolution order:
      1. message.message (nested Message on CallbackQuery, excluding Telethon str .message)
      2. message.message_id (Telethon CallbackQuery.Event / dict-like / legacy)
      3. message.id (Pyrogram / wzgram / Telethon Message.id; skipped for CallbackQuery where .id is query_id)
      4. fallback (if valid non-zero integer or convertible string)
    """
    if message is not None:
        if isinstance(message, dict):
            m_id = _to_valid_id(message.get("message_id") or message.get("id"))
            if m_id is not None:
                return m_id
        else:
            inner = _extract_inner_message(message)
            if inner is not None:
                m_id = _to_valid_id(getattr(inner, "message_id", None)) or _to_valid_id(
                    getattr(inner, "id", None)
                )
                if m_id is not None:
                    return m_id
            m_id = _to_valid_id(getattr(message, "message_id", None))
            if m_id is not None:
                return m_id
            if not _is_callback_query(message):
                m_id = _to_valid_id(getattr(message, "id", None))
                if m_id is not None:
                    return m_id

    return _to_valid_id(fallback)


def extract_client(message: Any, fallback: Any = None) -> Any:
    """
    Safely resolves the underlying Telegram client instance across
    Telethon events/messages, Pyrogram/wzgram messages, and custom objects.

    Resolution order:
      1. message.client  (Telethon event/custom.Message, custom wrappers)
      2. message._client (Pyrogram / wzgram Message, where the bound Client
                          is stored internally as _client)
      3. fallback        (Explicitly passed client or caller fallback)

    Returns None if no client can be resolved.
    """
    if message is None:
        return fallback

    from bot.utils.pyro_compat import PyroEventAdapter

    if isinstance(message, PyroEventAdapter):
        return message.client.pyro

    # 1. Legacy / explicit property
    client = getattr(message, "client", None)
    if client is not None:
        return client

    # 2. Pyrogram / wzgram internal client reference
    client = getattr(message, "_client", None)
    if client is not None:
        return client

    return fallback


def _unwrap_button_layers(btn: Any):
    """Return candidate button and nested type/inner objects across Telethon (Layer <=228 & 229+) and Pyrogram."""
    inner = getattr(btn, "button", None)
    base = inner if inner is not None else btn
    layers = [btn]
    if inner is not None and inner is not btn:
        layers.append(inner)
    for obj in (btn, base):
        b_type = getattr(obj, "type", None)
        if b_type is not None and b_type not in layers:
            layers.append(b_type)
    return base, layers


def _extract_button_to_dict(obj: Any) -> dict:
    """Safely extract to_dict() mapping from Telethon TLObject buttons if available."""
    to_dict = getattr(obj, "to_dict", None)
    if callable(to_dict):
        try:
            d = to_dict()
            if isinstance(d, dict):
                return d
        except Exception:
            pass
    return {}


def _extract_button_style_extra(layers: list[Any], raw_objs: tuple[Any, ...] = ()) -> dict:
    """Extract normalized style ('primary'|'danger'|'success') and icon ID from button layers."""
    extra: dict[str, Any] = {}
    for layer in layers:
        if "style" not in extra:
            st = getattr(layer, "style", None)
            if st is not None:
                if hasattr(st, "value"):
                    st_val = str(st.value).strip().lower()
                    if st_val in ("primary", "danger", "success"):
                        extra["style"] = st_val
                elif isinstance(st, str):
                    st_val = st.strip().lower()
                    if st_val in ("primary", "danger", "success"):
                        extra["style"] = st_val
                else:
                    if getattr(st, "bg_primary", False):
                        extra["style"] = "primary"
                    elif getattr(st, "bg_danger", False):
                        extra["style"] = "danger"
                    elif getattr(st, "bg_success", False):
                        extra["style"] = "success"
                    st_icon = getattr(st, "icon", None)
                    if st_icon is not None and not isinstance(st_icon, bool) and "icon" not in extra:
                        extra["icon"] = st_icon
        if "icon" not in extra:
            ic = getattr(layer, "icon_custom_emoji_id", None)
            if ic is None:
                ic = getattr(layer, "icon", None)
            if ic is not None and not isinstance(ic, bool):
                extra["icon"] = ic
    if ("style" not in extra or "icon" not in extra) and raw_objs:
        for obj in raw_objs:
            d = _extract_button_to_dict(obj)
            if not d:
                continue
            st_dict = d.get("style")
            if isinstance(st_dict, dict):
                if "style" not in extra:
                    if st_dict.get("bg_primary"):
                        extra["style"] = "primary"
                    elif st_dict.get("bg_danger"):
                        extra["style"] = "danger"
                    elif st_dict.get("bg_success"):
                        extra["style"] = "success"
                if "icon" not in extra and st_dict.get("icon") is not None:
                    extra["icon"] = st_dict["icon"]
    return extra


def _extract_button_payload(btn: Any) -> tuple[str | None, str | None, Any, dict]:
    """
    Extract (text, action_kind, action_value, extra) from any supported button object.
    Handles:
      - Pyrogram/wzgram InlineKeyboardButton
      - Telethon KeyboardButtonCallback / KeyboardButtonUrl (Layer <=228)
      - Telethon Layer 229+ KeyboardInlineButton with .type (InlineButtonTypeCallback, InlineButtonTypeUrl, etc.)
      - Telethon custom Button / MessageButton (.button wrappers)
      - Dict or 2-tuple button descriptors
    """
    if isinstance(btn, dict):
        text = str(btn.get("text", ""))
        style_extra: dict[str, Any] = {}
        if btn.get("style"):
            st = str(btn["style"]).strip().lower()
            if st in ("primary", "danger", "success"):
                style_extra["style"] = st
        if btn.get("icon") is not None:
            style_extra["icon"] = btn["icon"]
        elif btn.get("icon_custom_emoji_id") is not None:
            style_extra["icon"] = btn["icon_custom_emoji_id"]
        if btn.get("url"):
            return text, "url", str(btn["url"]), style_extra
        if btn.get("copy_text") is not None:
            return text, "copy", str(btn["copy_text"]), style_extra
        raw = btn.get("callback_data")
        if raw is None:
            raw = btn.get("data")
        return text, "callback", raw, style_extra

    if isinstance(btn, (list, tuple)) and len(btn) >= 2:
        return str(btn[0]), "callback", btn[1], {}

    base, layers = _unwrap_button_layers(btn)
    style_extra = _extract_button_style_extra(layers, (btn, base))
    text_val = getattr(btn, "text", None)
    if text_val is None:
        text_val = getattr(base, "text", None)
    if text_val is None:
        btn_dict = _extract_button_to_dict(base) or _extract_button_to_dict(btn)
        if btn_dict:
            text_val = btn_dict.get("text")
    text = "" if text_val is None else str(text_val)

    # Check non-callback URL / WebView actions across all layers
    for layer in layers:
        url_val = getattr(layer, "url", None)
        if url_val:
            return text, "url", str(url_val), dict(style_extra)
        web_app = getattr(layer, "web_app", None)
        if web_app is not None:
            return text, "passthru", web_app, dict(style_extra)
        login_url = getattr(layer, "login_url", None)
        if login_url is not None:
            return text, "passthru", login_url, dict(style_extra)

    # Check Pyrogram / Layer-229 switch_inline / copy_text / user_profile / buy / game actions
    for layer in layers:
        sw = getattr(layer, "switch_inline_query", None)
        if sw is not None:
            return text, "switch_inline", str(sw), {**style_extra, "same_peer": False}
        sw_cur = getattr(layer, "switch_inline_query_current_chat", None)
        if sw_cur is not None:
            return text, "switch_inline", str(sw_cur), {**style_extra, "same_peer": True}
        sw_chosen = getattr(layer, "switch_inline_query_chosen_chat", None)
        if sw_chosen is not None:
            return text, "passthru", sw_chosen, dict(style_extra)
        # Telethon KeyboardButtonSwitchInline or Layer 229 InlineButtonTypeSwitchInline
        if hasattr(layer, "query") and (
            "switchinline" in type(layer).__name__.lower() or hasattr(layer, "same_peer")
        ):
            q_val = getattr(layer, "query", "") or ""
            return text, "switch_inline", str(q_val), {**style_extra, "same_peer": bool(getattr(layer, "same_peer", False))}
        copy_val = getattr(layer, "copy_text", None)
        if copy_val is not None:
            return text, "copy", copy_val, dict(style_extra)
        uid_val = getattr(layer, "user_id", None)
        if uid_val is not None and not isinstance(uid_val, bool):
            return text, "user_id", uid_val, dict(style_extra)
        if getattr(layer, "pay", False) or getattr(layer, "callback_game", None) is not None:
            return text, "passthru", True, dict(style_extra)

    # Extract callback data across attributes: .callback_data, .data, inner .type.data
    raw_data = None
    for layer in layers:
        cand = getattr(layer, "callback_data", None)
        if cand is not None and cand != b"" and cand != "":
            raw_data = cand
            break
    if raw_data is None:
        for layer in layers:
            cand = getattr(layer, "data", None)
            if cand is not None and cand != b"" and cand != "":
                raw_data = cand
                break

    # TLObject to_dict() fallback (resilient against wrapped/unusual TL button layers)
    if raw_data is None:
        for obj in (btn, base):
            d = _extract_button_to_dict(obj)
            if not d:
                continue
            t_dict = d.get("type") if isinstance(d.get("type"), dict) else {}
            if d.get("url") or t_dict.get("url"):
                return text, "url", str(d.get("url") or t_dict.get("url")), dict(style_extra)
            if d.get("copy_text") is not None or t_dict.get("copy_text") is not None:
                c_txt = d.get("copy_text") if d.get("copy_text") is not None else t_dict.get("copy_text")
                return text, "copy", str(c_txt), dict(style_extra)
            dict_data = d.get("data")
            if dict_data is None or dict_data == b"":
                dict_data = t_dict.get("data")
            if dict_data is not None and dict_data != b"":
                raw_data = dict_data
                break

    return text, "callback", raw_data, style_extra


def _resolve_pyro_button_style_value(style: str | None) -> Any:
    if not style:
        return None
    norm = str(style).strip().lower()
    if norm not in ("primary", "danger", "success"):
        return None
    try:
        from wzgram.enums import ButtonStyle
    except ImportError:
        ButtonStyle = None
    if ButtonStyle is None:
        try:
            from pyrogram.enums import ButtonStyle
        except ImportError:
            ButtonStyle = None
    return norm if ButtonStyle is None else getattr(ButtonStyle, norm.upper(), None)


def _resolve_copy_text_button_class():
    try:
        from wzgram.types import CopyTextButton
    except ImportError:
        CopyTextButton = None
    if CopyTextButton is None:
        try:
            from pyrogram.types import CopyTextButton
        except ImportError:
            CopyTextButton = None
    return CopyTextButton


def _build_pyro_inline_button(InlineKeyboardButton, text: str, extra: dict, **kwargs):
    """Build InlineKeyboardButton preserving style and custom emoji icon when supported."""
    import inspect

    try:
        params = inspect.signature(InlineKeyboardButton.__init__).parameters
    except (TypeError, ValueError):
        params = {}

    call_kwargs = dict(kwargs)
    style = extra.get("style")
    if style and "style" in params:
        resolved = _resolve_pyro_button_style_value(style)
        if resolved is not None:
            call_kwargs["style"] = resolved
    icon = extra.get("icon")
    if icon is not None and "icon_custom_emoji_id" in params:
        call_kwargs["icon_custom_emoji_id"] = str(icon)
    return InlineKeyboardButton(text=text, **call_kwargs)


def convert_buttons_to_pyrogram(buttons: Any) -> Any:
    """
    Safely adapts button matrices (including Telethon custom.Button structures and Layer 229+ KeyboardInlineButton)
    into Pyrogram / wzgram InlineKeyboardMarkup objects.
    Returns None if buttons is None, empty ([], [[]], InlineKeyboardMarkup([])), or cannot be converted,
    so Telegram clears inline markup without emitting an invalid empty ReplyInlineMarkup(rows=[]).
    """
    if buttons is None:
        return None

    try:
        from wzgram.types import InlineKeyboardButton, InlineKeyboardMarkup
    except ImportError:
        try:
            from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup
        except ImportError:
            return None

    from bot.utils.callback_protocol import validate_callback_data

    # Unwrap InlineKeyboardMarkup directly if passed
    matrix = getattr(buttons, "inline_keyboard", buttons)

    # Return None on empty button matrices so edit_text/send_message omits reply_markup instead of
    # sending ReplyInlineMarkup(rows=[]) which Telegram rejects with 400 REPLY_MARKUP_INVALID.
    if isinstance(matrix, (list, tuple)) and len(matrix) == 0:
        return None

    # If it's a flat list, wrap into a single row
    if isinstance(matrix, (list, tuple)) and matrix and not isinstance(matrix[0], (list, tuple)):
        matrix = [matrix]

    keyboard = []
    try:
        for row in matrix:
            if not isinstance(row, (list, tuple)):
                continue
            row_buttons = []
            for btn in row:
                if btn is None:
                    continue
                inner_btn = getattr(btn, "button", None)
                if not (
                    isinstance(btn, (dict, list, tuple))
                    or hasattr(btn, "text")
                    or (inner_btn is not None and hasattr(inner_btn, "text"))
                    or callable(getattr(btn, "to_dict", None))
                ):
                    continue
                text, kind, val, extra = _extract_button_payload(btn)
                if kind == "copy":
                    if val is None:
                        continue
                    copy_str = str(getattr(val, "text", getattr(val, "copy_text", val)))
                    if not copy_str or len(copy_str) > MAX_COPY_TEXT_LEN:
                        continue
                    CopyTextButton = _resolve_copy_text_button_class()
                    if isinstance(btn, InlineKeyboardButton):
                        row_buttons.append(btn)
                    else:
                        copy_obj = val if (CopyTextButton is None or isinstance(val, CopyTextButton)) else CopyTextButton(text=copy_str)
                        row_buttons.append(_build_pyro_inline_button(InlineKeyboardButton, text, extra, copy_text=copy_obj))
                elif isinstance(btn, InlineKeyboardButton):
                    if kind != "callback":
                        row_buttons.append(btn)
                    else:
                        cb_data = val
                        safe_cb = validate_callback_data(cb_data)
                        if safe_cb != cb_data:
                            row_buttons.append(_build_pyro_inline_button(InlineKeyboardButton, btn.text, extra, callback_data=safe_cb))
                        else:
                            row_buttons.append(btn)
                elif kind == "url" and val:
                    row_buttons.append(_build_pyro_inline_button(InlineKeyboardButton, text, extra, url=str(val)))
                elif kind == "switch_inline":
                    if extra.get("same_peer"):
                        row_buttons.append(_build_pyro_inline_button(InlineKeyboardButton, text, extra, switch_inline_query_current_chat=str(val or "")))
                    else:
                        row_buttons.append(_build_pyro_inline_button(InlineKeyboardButton, text, extra, switch_inline_query=str(val or "")))
                elif kind == "user_id" and val is not None:
                    row_buttons.append(_build_pyro_inline_button(InlineKeyboardButton, text, extra, user_id=val))
                else:
                    raw_data = val
                    if raw_data is None or raw_data == b"" or raw_data == "":
                        btn_type_obj = getattr(btn, "type", None)
                        LOGS.warning(
                            f"[ButtonConvert] Missing callback payload for button type={type(btn).__name__} "
                            f"inner_type={type(btn_type_obj).__name__ if btn_type_obj is not None else None} "
                            f"text={text!r} attrs={sorted(k for k in getattr(btn, '__dict__', {}).keys())}"
                        )
                    safe_cb = validate_callback_data(raw_data if raw_data is not None else b"")
                    row_buttons.append(_build_pyro_inline_button(InlineKeyboardButton, text, extra, callback_data=safe_cb))
            if row_buttons:
                keyboard.append(row_buttons)
        if keyboard:
            return InlineKeyboardMarkup(keyboard)
        elif isinstance(matrix, (list, tuple)):
            # All inner rows were empty; omit reply_markup instead of empty ReplyInlineMarkup(rows=[])
            return None
    except Exception as exc:
        LOGS.warning(f"[ButtonConvert] Failed to convert buttons to Pyrogram: {exc}", exc_info=True)
    return None


def _write_file(path, content):
    from bot.utils.bot_utils import atomic_write_text

    atomic_write_text(path, content)


def _is_valid_user_token(user: str | int) -> bool:
    return user is not None and not isinstance(user, bool) and bool(str(user).strip())


def user_is_allowed(user: str | int):
    if not _is_valid_user_token(user):
        return False
    user = str(user)
    return user in conf.OWNER.split() or user in _bot.temp_users


def user_is_owner(user: str | int):
    if not _is_valid_user_token(user):
        return False
    user = str(user)
    return user in conf.OWNER.split()


def user_is_dev(user):
    if not _is_valid_user_token(user):
        return False
    try:
        user = int(user)
    except (ValueError, TypeError):
        return False
    return user == conf.DEV


def pm_is_allowed(in_group=False, in_pm=False):
    if in_pm:
        return not conf.NO_TEMP_PM
    if in_group:
        return _bot.temp_only_in_group


def temp_is_allowed(user: str | int):
    user = str(user)
    return user in _bot.temp_users


def turn(turn_id: str = None):
    if turn_id:
        return turn_id in _bot.r_queue
    return _bot.r_queue


async def wait_for_turn(turn_id: str, msg):
    from bot.utils.callback_protocol import validate_callback_data

    cb_data = validate_callback_data(f"cancel_turn {turn_id}")
    cancel_btn = ui_button("Cancel", data=cb_data, style="danger")
    reply_markup = convert_buttons_to_pyrogram([[cancel_btn]])
    if hasattr(msg, "edit_reply_markup"):
        await tg_gate.execute(
            msg.edit_reply_markup,
            reply_markup=reply_markup,
            max_retries=1,
            max_wait=5.0,
            raise_on_flood=False,
            priority=tg_gate.PRIORITY_NORMAL,
        )
    else:
        await edit_message(
            msg,
            getattr(msg, "text", None) or "`Waiting till previous process gets completed.`",
            buttons=[[cancel_btn]],
            force=True,
            min_interval=0.0,
        )
    while turn(turn_id):
        await asyncio.sleep(5)
        if _bot.r_queue and _bot.r_queue[0] == turn_id:
            await try_delete(msg)
            return 1


def waiting_for_turn():
    return turn() and len(turn()) > 1


async def clean_old_message(e, pyro=None, *, answer: bool = True):
    if answer:
        from bot.utils.callback_protocol import safe_callback_answer

        await safe_callback_answer(e, "⛔ Old button. Removing…", show_alert=False)

    async def _async_delete():
        await asyncio.sleep(2)
        try:
            if hasattr(e, "message") and e.message is not None:
                await tg_gate.execute(e.message.delete, max_retries=1, raise_on_flood=False)
            elif hasattr(e, "delete"):
                await tg_gate.execute(e.delete, max_retries=1, raise_on_flood=False)
        except Exception:
            pass

    track_background_task(_async_delete(), name="clean_old_message")



async def try_delete(msg):
    target = msg
    if target is not None and not hasattr(target, "delete") and hasattr(target, "message"):
        inner = getattr(target, "message", None)
        if inner is not None and hasattr(inner, "delete"):
            target = inner
    if target is None or not hasattr(target, "delete"):
        return
    try:
        await tg_gate.execute(target.delete, max_retries=1, raise_on_flood=False)
    except errors.rpcerrorlist.MessageDeleteForbiddenError:
        await reply_message(target, f"`{enquip3()}`")
    except pyro_errors.exceptions.forbidden_403.MessageDeleteForbidden:
        await reply_message(target, f"`{enquip3()}`", quote=True)
    except Exception as _exc:
        await logger(_exc)


async def get_cached(dl: str, sender, user: int, e, op, queue_id=None):
    from bot.workers.downloaders import dl_helpers

    prefetch_manager = dl_helpers.prefetch_manager
    dl_check = Path(dl)
    dl_check2 = Path(dl + ".temp")
    # A caller without a queue id may be reusing its own multi-pass input.
    # A lookahead caller with an explicit id must prove the cache belongs to
    # that job: a stale file at a common filename is not a receipt.
    trusted_final = queue_id is None
    tracked_task = None
    tracked_stage = None
    failed_claims = set()

    def _dl_identity():
        try:
            entry = dl_check.stat()
            return (entry.st_dev, entry.st_ino, entry.st_size, entry.st_mtime_ns)
        except OSError:
            return None

    initial_identity = _dl_identity()

    def _dl_is_ready() -> bool:
        try:
            return dl_check.is_file() and dl_check.stat().st_size > 0
        except OSError:
            return False

    def _tracked_direct_completion() -> bool:
        # Legacy tasks can write directly to dl instead of registering a
        # managed .ready part. Accept only the exact tracked task's successful
        # result or its known direct staging path changing during completion.
        if tracked_task is None or not tracked_task.done() or tracked_task.cancelled():
            return False
        try:
            result = tracked_task.result()
        except (Exception, asyncio.CancelledError):
            return False
        if not _dl_is_ready():
            return False
        if isinstance(result, (str, os.PathLike)) and os.path.abspath(result) == os.path.abspath(dl):
            return True
        return bool(
            tracked_stage and os.path.abspath(tracked_stage) == os.path.abspath(dl)
            and _dl_identity() != initial_identity
        )

    async def _try_promote_ready(qid) -> bool:
        nonlocal trusted_final
        if trusted_final and _dl_is_ready():
            return True
        claim_qid = qid if qid is not None else prefetch_manager.find_qid_by_dl(dl)
        promoted = None
        if claim_qid is not None and claim_qid not in failed_claims:
            try:
                promoted = await prefetch_manager.claim_ready_async(claim_qid, dl)
            except Exception as exc:
                failed_claims.add(claim_qid)
                LOGS.warning(f"[get_cached] Failed promoting ready prefetch for qid={claim_qid}: {exc}")
        if promoted and _dl_is_ready():
            trusted_final = True
            return True
        if _tracked_direct_completion():
            trusted_final = True
            return True
        return False

    def _stage_file_stat(stage_p: str | None) -> tuple[int, int]:
        if not stage_p:
            return -1, -1
        for cand in (f"{stage_p}.temp", stage_p):
            try:
                st = os.stat(cand)
                if os.path.isfile(cand):
                    mtime_ns = getattr(st, "st_mtime_ns", int(st.st_mtime * 1_000_000_000))
                    return int(st.st_size), int(mtime_ns)
            except OSError:
                continue
        return -1, -1

    def _getfile_chunks_snapshot() -> int:
        try:
            return int(getattr(tg_gate.media_gate, "_getfile_chunks_count", 0) or 0)
        except (TypeError, ValueError):
            return 0

    def _dl_heartbeat_snapshot(qid, stage_p: str | None) -> float:
        hb_fn = getattr(dl_helpers, "get_download_heartbeat", None)
        if callable(hb_fn):
            try:
                return float(hb_fn(target_qid=qid, stage_path=stage_p) or 0.0)
            except Exception:
                return 0.0
        return 0.0

    async def _safe_status_edit(target, text: str) -> None:
        if not target:
            return
        try:
            await edit_message(target, text)
        except errors.rpcerrorlist.MessageNotModifiedError:
            pass
        except (errors.FloodWaitError, pyro_errors.FloodWait) as fw_err:
            wait_s = getattr(fw_err, "seconds", None)
            if wait_s is None:
                wait_s = getattr(fw_err, "value", 30)
            wait_s = float(wait_s if wait_s is not None else 30)
            await tg_gate.record_flood_wait(wait_s, method="edit")
        except Exception:
            pass

    try:
        eff_qid = queue_id if queue_id is not None else prefetch_manager.find_qid_by_dl(dl)

        # 1. Fast path: already at final `dl` path or already `.ready` in PrefetchManager
        if await _try_promote_ready(eff_qid):
            if e:
                await _safe_status_edit(e, "`Using cached download…`")
            if op:
                await _safe_status_edit(op, "`Using cached download…`")
            if e or op:
                await asyncio.sleep(1)
            _bot.cached = bool(prefetch_manager.ready)
            return True

        # 2. Active CACHE_DL v2 in-flight prefetch (.part -> .ready)
        matched_qid, in_flight_task, stage_path = prefetch_manager.get_in_flight(
            eff_qid, target_dl=dl if queue_id is None else None
        )
        tracked_task, tracked_stage = in_flight_task, stage_path
        if matched_qid is not None:
            eff_qid = matched_qid

        if in_flight_task is not None and not in_flight_task.done():
            prog_msg = f"{enmoji()} Waiting for download to complete"
            false_prog = "..."
            last_size = -1
            last_mtime_ns = -1
            last_chunks = _getfile_chunks_snapshot()
            last_hb = _dl_heartbeat_snapshot(eff_qid, stage_path)
            stale_checks = 0
            wait_start = time.monotonic()
            startup_grace = 30.0
            max_wait_seconds = 3600.0

            while not in_flight_task.done():
                if await _try_promote_ready(eff_qid):
                    break

                curr_size, curr_mtime_ns = _stage_file_stat(stage_path)
                curr_chunks = _getfile_chunks_snapshot()
                curr_hb = _dl_heartbeat_snapshot(eff_qid, stage_path)
                elapsed = time.monotonic() - wait_start
                # wzgram pre-truncates .temp to full file_size at t=0s; treat advancing
                # mtime, GetFile chunk counters, or download progress heartbeats as live progress.
                made_progress = curr_chunks > last_chunks or curr_hb > last_hb
                if curr_size >= 0:
                    if last_size < 0 or curr_size != last_size or curr_mtime_ns != last_mtime_ns:
                        made_progress = True
                    last_size = curr_size
                    last_mtime_ns = curr_mtime_ns
                last_chunks = curr_chunks
                last_hb = curr_hb

                if made_progress:
                    stale_checks = 0
                elif curr_size >= 0 or elapsed >= startup_grace:
                    stale_checks += 1

                if stale_checks >= 8 or elapsed > max_wait_seconds:
                    LOGS.info(
                        f"[get_cached] In-flight prefetch stalled for qid={eff_qid} "
                        f"({os.path.basename(dl)}, elapsed={elapsed:.1f}s); falling back to direct download."
                    )
                    break

                false_prog = "..." if len(false_prog) > 20 else false_prog
                if e:
                    await _safe_status_edit(e, "`" + prog_msg + false_prog + "`")
                if op:
                    sender_name = getattr(sender, "first_name", str(user)) if sender else str(user)
                    await _safe_status_edit(
                        op,
                        f"{enmoji()} `Waiting for` [{sender_name}'s](tg://user?id={user}) `download to complete{false_prog}`",
                    )
                false_prog += "."

                try:
                    await asyncio.wait_for(asyncio.shield(in_flight_task), timeout=15.0)
                except TimeoutError:
                    continue
                except asyncio.CancelledError:
                    if in_flight_task.cancelled():
                        break
                    raise
                except Exception:
                    break

            if await _try_promote_ready(eff_qid):
                if e:
                    await _safe_status_edit(e, "`Using cached download…`")
                if op:
                    await _safe_status_edit(op, "`Using cached download…`")
                _bot.cached = bool(prefetch_manager.ready)
                return True

        # 3. Legacy `dl.temp` fallback path (non-PrefetchManager downloads / orphaned `.temp` cleanup)
        legacy_direct_path = bool(
            tracked_stage and os.path.abspath(tracked_stage) == os.path.abspath(dl)
        )
        if (queue_id is None or legacy_direct_path) and not _dl_is_ready() and await file_io(dl_check2.is_file):
            prog_msg = f"{enmoji()} Waiting for download to complete"
            false_prog = "..."
            last_size = -1
            last_mtime_ns = -1
            last_chunks = _getfile_chunks_snapshot()
            last_hb = _dl_heartbeat_snapshot(eff_qid, str(dl_check2))
            stale_checks = 0
            wait_start = time.monotonic()
            max_wait_seconds = 3600.0
            while await file_io(dl_check2.is_file):
                cache_task = getattr(dl_helpers, "_cache_task", None)
                if cache_task is None or cache_task.done():
                    if _dl_is_ready():
                        break
                    await file_io(s_remove, str(dl_check2))
                    _bot.cached = bool(prefetch_manager.ready)
                    LOGS.info(
                        f"[get_cached] Cleaned orphaned legacy temp file {os.path.basename(str(dl_check2))}; "
                        "falling back to direct download."
                    )
                    return False

                try:
                    st = await file_io(dl_check2.stat)
                    curr_size = int(st.st_size)
                    curr_mtime_ns = int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1_000_000_000)))
                except OSError:
                    curr_size = -1
                    curr_mtime_ns = -1
                curr_chunks = _getfile_chunks_snapshot()
                curr_hb = _dl_heartbeat_snapshot(eff_qid, str(dl_check2))
                made_progress = curr_chunks > last_chunks or curr_hb > last_hb
                if curr_size >= 0:
                    if last_size < 0 or curr_size != last_size or curr_mtime_ns != last_mtime_ns:
                        made_progress = True
                    last_size = curr_size
                    last_mtime_ns = curr_mtime_ns
                last_chunks = curr_chunks
                last_hb = curr_hb
                if made_progress:
                    stale_checks = 0
                else:
                    stale_checks += 1

                if stale_checks >= 8 or (time.monotonic() - wait_start) > max_wait_seconds:
                    if _dl_is_ready():
                        break
                    await file_io(s_remove, str(dl_check2))
                    _bot.cached = bool(prefetch_manager.ready)
                    LOGS.info(
                        f"[get_cached] Legacy temp file {os.path.basename(str(dl_check2))} stalled; "
                        "falling back to direct download."
                    )
                    return False

                false_prog = "..." if len(false_prog) > 20 else false_prog
                if e:
                    await _safe_status_edit(e, "`" + prog_msg + false_prog + "`")
                if op:
                    sender_name = getattr(sender, "first_name", str(user)) if sender else str(user)
                    await _safe_status_edit(
                        op,
                        f"{enmoji()} `Waiting for` [{sender_name}'s](tg://user?id={user}) `download to complete{false_prog}`",
                    )
                false_prog += "."
                try:
                    await asyncio.wait_for(asyncio.shield(cache_task), timeout=15.0)
                except TimeoutError:
                    continue
                except asyncio.CancelledError:
                    if cache_task.cancelled():
                        break
                    raise
                except Exception:
                    break

        if await _try_promote_ready(eff_qid):
            _bot.cached = bool(prefetch_manager.ready)
            return True

        LOGS.info(
            f"[get_cached] No cached prefetch available for qid={eff_qid} "
            f"({os.path.basename(dl)}); falling back to direct download."
        )
        if e:
            await _safe_status_edit(e, "`Cached download unavailable\nDownloading…`")
        if op:
            await _safe_status_edit(op, "`Cached download unavailable\nDownloading…`")
        _bot.cached = bool(prefetch_manager.ready)
        return False
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        LOGS.info(
            f"[get_cached] Cached download check failed cleanly for {os.path.basename(dl)}: {exc}; "
            "falling back to direct download."
        )
        if e:
            await _safe_status_edit(e, "`Cached download unavailable\nDownloading…`")
        if op:
            await _safe_status_edit(op, "`Cached download unavailable\nDownloading…`")
        _bot.cached = bool(prefetch_manager.ready)
        return False


def valid_range(args: str):
    if isinstance(args, str):
        return (
            len(args.split("-")) == 2
            and (args.split("-")[0].strip()).isdigit()
            and (args.split("-")[1].strip()).isdigit()
            and args.split("-")[0].strip() != args.split("-")[1].strip()
        )


async def enpause(message):
    pause_msg = (
        " `Bot has been paused to continue, unpause bot using the /pause command`"
    )
    edited = False
    while _bot.paused:
        if get_pause_status() == "rss":
            if len(_bot.paused) == 1:
                break
        if not edited:
            try:
                await edit_message(message, enmoji() + pause_msg, force=True)
                edited = True
            except pyro_errors.FloodWait as e:
                await tg_gate.record_flood_wait(e.value, method="edit")
                await asyncio.sleep(min(float(e.value), 30.0))
                continue
            except pyro_errors.BadRequest:
                edited = True
            except Exception as _exc:
                await logger(_exc)
                edited = True
        await asyncio.sleep(15)


def get_expanded_chats(chats):
    expanded_chat = []
    for chat in chats:
        (
            expanded_chat.append(str(chat))
            if chat
            else expanded_chat.extend(conf.RSS_CHAT.split())
        )
    return expanded_chat


async def send_rss(msg: str, chat_ids: list = None):
    try:
        event = None
        chats = (
            [chat_ids] if not isinstance(chat_ids, list) else chat_ids
        )  # backward compatibility
        for chat in get_expanded_chats(chats):
            top_chat = chat.split(":")
            chat, top_id = (
                map(int, top_chat) if len(top_chat) > 1 else (int(top_chat[0]), None)
            )
            event = await avoid_flood(tele.send_message, chat, msg, reply_to=top_id)
        return event
    except Exception as _exc:
        await logger(_exc)
        return None


async def avoid_flood(func, *args, **kwargs):
    return await tg_gate.execute(func, *args, **kwargs)


async def edit_message(message, text: str, buttons=None, **kwargs):
    """
    A function to edit message safely with FloodWait handling, coalescing, and pacing
    """
    if not message:
        return None
    try:
        is_cb = _is_callback_query(message)
        min_interval = kwargs.pop(
            "min_interval",
            0.0 if is_cb else getattr(conf, "TELEGRAM_MESSAGE_EDIT_MIN_INTERVAL", 30.0),
        )
        force = kwargs.pop("force", is_cb)
        priority = kwargs.pop(
            "priority",
            tg_gate.PRIORITY_HIGH if is_cb else tg_gate.PRIORITY_NORMAL,
        )
        return await tg_gate.safe_edit_message(
            message,
            text,
            buttons=buttons,
            min_interval=min_interval,
            force=force,
            priority=priority,
            **kwargs,
        )
    except Exception as _exc:
        await logger(_exc)
        return None


def _coerce_telethon_icon_id(icon_val: Any) -> int | None:
    if icon_val is None or isinstance(icon_val, bool):
        return None
    try:
        return int(icon_val)
    except (TypeError, ValueError):
        return None


def convert_buttons_to_telethon(buttons: Any) -> Any:
    """Convert Pyrogram InlineKeyboardMarkup or button matrix into Telethon Button rows."""
    if buttons is None:
        return None
    matrix = getattr(buttons, "inline_keyboard", buttons)
    if not isinstance(matrix, (list, tuple)):
        return buttons
    if len(matrix) == 0:
        return None
    if matrix and not isinstance(matrix[0], (list, tuple)):
        matrix = [matrix]

    from bot.utils.callback_protocol import validate_callback_data

    tele_rows = []
    for row in matrix:
        if not isinstance(row, (list, tuple)):
            continue
        t_row = []
        for btn in row:
            if btn is None:
                continue
            text_val, kind, val, extra = _extract_button_payload(btn)
            style = extra.get("style")
            tele_icon = _coerce_telethon_icon_id(extra.get("icon"))
            style_kwargs = {}
            if style is not None:
                style_kwargs["style"] = style
            if tele_icon is not None:
                style_kwargs["icon"] = tele_icon

            if kind == "url" and val:
                t_row.append(Button.url(text_val, str(val), **style_kwargs))
            elif kind == "switch_inline":
                t_row.append(
                    Button.switch_inline(
                        text_val,
                        query=str(val or ""),
                        same_peer=bool(extra.get("same_peer")),
                        **style_kwargs,
                    )
                )
            elif kind == "copy":
                if val is None:
                    continue
                copy_txt = str(getattr(val, "text", getattr(val, "copy_text", val)))
                if not copy_txt or len(copy_txt) > MAX_COPY_TEXT_LEN:
                    continue
                try:
                    from bot.utils.ui_utils import build_telethon_copy_button

                    btn_obj = build_telethon_copy_button(
                        text_val,
                        copy_txt,
                        style=style,
                        icon=tele_icon,
                    )
                    if btn_obj is not None:
                        t_row.append(btn_obj)
                except Exception:
                    continue
            elif kind == "user_id" and val is not None:
                t_row.append(Button.url(text_val, f"tg://user?id={val}", **style_kwargs))
            elif kind == "callback":
                safe_cb = validate_callback_data(val if val is not None else b"")
                t_row.append(Button.inline(text_val, data=safe_cb, **style_kwargs))
            else:
                t_row.append(btn)
        if t_row:
            tele_rows.append(t_row)
    return tele_rows or None


async def edit_progress_message(
    message: Any,
    text: str,
    reply_markup: Any = None,
    max_wait: float = 1.0,
    priority: int | None = None,
    parse_mode: str | None = None,
    disable_preview: bool | None = None,
) -> Any:
    """Safely edit a download/upload progress message across Telethon and Pyrogram."""
    if not message:
        return None
    if priority is None:
        priority = tg_gate.PRIORITY_NORMAL

    from bot.utils.tg_gate import normalize_parse_mode

    mod = getattr(type(message), "__module__", "")
    is_telethon = (isinstance(mod, str) and "telethon" in mod.lower()) or (
        not hasattr(message, "edit_text")
        and not hasattr(message, "edit_caption")
        and hasattr(message, "edit")
    )
    if is_telethon:
        tele_buttons = convert_buttons_to_telethon(reply_markup)
        tele_kwargs: dict[str, Any] = {
            "buttons": tele_buttons,
            "max_wait": max_wait,
            "raise_on_flood": False,
            "max_retries": 1,
            "priority": priority,
        }
        if parse_mode is not None:
            tele_kwargs["parse_mode"] = normalize_parse_mode(parse_mode, is_pyrogram=False)
        if disable_preview is not None:
            tele_kwargs["link_preview"] = not bool(disable_preview)
        return await tg_gate.execute(
            message.edit,
            text,
            **tele_kwargs,
        )

    pyro_markup = convert_buttons_to_pyrogram(reply_markup) if reply_markup is not None else None
    pyro_kwargs: dict[str, Any] = {
        "reply_markup": pyro_markup,
        "max_wait": max_wait,
        "raise_on_flood": False,
        "max_retries": 1,
        "priority": priority,
    }
    if parse_mode is not None:
        pyro_kwargs["parse_mode"] = normalize_parse_mode(parse_mode, is_pyrogram=True)

    if getattr(message, "photo", False):
        return await tg_gate.execute(
            message.edit_caption,
            caption=text,
            **pyro_kwargs,
        )

    if disable_preview is not None:
        pyro_kwargs["disable_web_page_preview"] = bool(disable_preview)

    return await tg_gate.execute(
        message.edit_text,
        text=text,
        **pyro_kwargs,
    )


class ThrowingArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        raise ArgumentParserError(message)


def line_split(line):
    return [t.strip("\"'") for t in re.findall(r'[^\s"]+|"[^"]*"', line)]


def get_args(*args, to_parse: str, get_unknown=False):
    parser = ThrowingArgumentParser(
        description="parse command flags", exit_on_error=False, add_help=False
    )
    for arg in args:
        if isinstance(arg, list):
            parser.add_argument(arg[0], action=arg[1], required=False)
        else:
            parser.add_argument(arg, type=str, required=False)
    flag, unknowns = parser.parse_known_args(line_split(to_parse))
    if get_unknown:
        unknown = " ".join(map(str, unknowns))
        return flag, unknown
    return flag


def _extract_pyro_context_kwargs(message: Any, target_kwargs: dict[str, Any]) -> None:
    """Copy concrete thread/topic/business identifiers from a Pyrogram/wzgram message."""
    for attr in ("message_thread_id", "direct_messages_topic_id"):
        val = getattr(message, attr, None)
        if isinstance(val, int) and not isinstance(val, bool) and not hasattr(val, "_mock_name"):
            target_kwargs.setdefault(attr, val)
    biz_id = getattr(message, "business_connection_id", None)
    if isinstance(biz_id, str) and biz_id and not hasattr(biz_id, "_mock_name"):
        target_kwargs.setdefault("business_connection_id", biz_id)


async def pyro_unquoted_send(
    message: Any,
    client_method: str,
    fallback_method: str,
    payload: Any,
    **kwargs: Any,
) -> Any:
    """Send an unquoted Pyrogram/wzgram message/media without passing deprecated quote=False."""
    call_kwargs = dict(kwargs)
    call_kwargs.pop("quote", None)
    client = extract_client(message)
    chat_id = extract_chat_id(message)
    client_fn = getattr(client, client_method, None) if client is not None else None
    if callable(client_fn) and chat_id is not None:
        _extract_pyro_context_kwargs(message, call_kwargs)
        return await tg_gate.execute(client_fn, chat_id, payload, **call_kwargs)
    fallback_fn = getattr(message, fallback_method)
    return await tg_gate.execute(fallback_fn, payload, **call_kwargs)


async def reply_message(message, text, quote=True, **kwargs):
    """A function to reply messages safely with FloodWait handling"""
    from bot.utils.tg_gate import _is_pyrogram_message, normalize_parse_mode

    call_kwargs = dict(kwargs)
    buttons = call_kwargs.pop("buttons", None)
    disable_preview = call_kwargs.pop("disable_preview", None)

    is_pyro = isinstance(message, pyrogram.types.Message) or _is_pyrogram_message(message)
    if "parse_mode" in call_kwargs and call_kwargs["parse_mode"] is not None:
        call_kwargs["parse_mode"] = normalize_parse_mode(call_kwargs["parse_mode"], is_pyrogram=is_pyro)

    if is_pyro:
        if buttons is not None and "reply_markup" not in call_kwargs:
            pyro_markup = convert_buttons_to_pyrogram(buttons)
            if pyro_markup is not None:
                call_kwargs["reply_markup"] = pyro_markup
        if disable_preview is not None:
            call_kwargs.setdefault("disable_web_page_preview", bool(disable_preview))
        call_kwargs.pop("quote", None)
        if quote:
            msg_id = extract_message_id(message)
            if (
                msg_id is not None
                and "reply_parameters" not in call_kwargs
                and "reply_to_message_id" not in call_kwargs
            ):
                reply_params_cls = getattr(getattr(pyrogram, "types", None), "ReplyParameters", None)
                if reply_params_cls is not None:
                    call_kwargs["reply_parameters"] = reply_params_cls(message_id=msg_id)
                else:
                    call_kwargs["reply_to_message_id"] = msg_id
            return await tg_gate.execute(message.reply, text, **call_kwargs)
        return await pyro_unquoted_send(message, "send_message", "reply", text, **call_kwargs)
    else:
        if buttons is not None:
            tele_buttons = convert_buttons_to_telethon(buttons)
            if tele_buttons is not None:
                call_kwargs["buttons"] = tele_buttons
        if disable_preview is not None:
            call_kwargs.setdefault("link_preview", not bool(disable_preview))
        func = message.reply if quote else message.respond
        return await tg_gate.execute(func, text, **call_kwargs)


async def bc_msg(text, except_user=None, mlist=None, parse_mode=None):
    """Broadcast a message to every registered user in bot and optionally return a list of the messages"""
    if mlist is None:
        mlist = []

    send_kwargs = {"max_wait": 3.0, "raise_on_flood": False}
    if parse_mode is not None:
        from bot.utils.tg_gate import normalize_parse_mode

        send_kwargs["parse_mode"] = normalize_parse_mode(parse_mode, is_pyrogram=True)

    owner_users = {int(u) for u in conf.OWNER.split()}
    if except_user is not None:
        owner_users.discard(except_user)

    for u in owner_users:
        try:
            e = await tg_gate.execute(pyro.send_message, u, text, **send_kwargs)
            if e:
                mlist.append(e)
        except Exception as _exc:
            log(_exc)

    temp_users = {int(u) for u in _bot.temp_users}
    if except_user is not None:
        temp_users.discard(except_user)
    temp_users.difference_update(owner_users)

    for u in temp_users:
        try:
            e = await tg_gate.execute(pyro.send_message, u, text, **send_kwargs)
            if e:
                mlist.append(e)
        except Exception:
            pass
            # log(Exception)

    if conf.LOG_CHANNEL:
        try:
            e = await tg_gate.execute(
                pyro.send_message,
                conf.LOG_CHANNEL,
                text,
                **send_kwargs,
            )
            if e:
                mlist.append(e)
        except Exception as _exc:
            log(_exc)
    return mlist


async def report_encode_status(
    process,
    _id,
    stderr,
    msg,
    user,
    file=None,
    _is="Encoding",
    msg_2_delete=None,
    log_msg=None,
    pyro_msg=False,
    stdout=None,
    exe_prefix="ffmpeg",
):
    _dir, file = os.path.split(file) if file else ("", "")
    if not msg and not log_msg:
        return
    if msg_2_delete:
        try:
            await msg_2_delete.delete()
        except Exception:
            pass
    cancelled = None
    log_id = None
    reportee = None
    report = None
    if log_msg:
        log_cid = extract_chat_id(log_msg)
        log_mid = extract_message_id(log_msg)
        log_id = f"{log_cid}:{log_mid}" if (log_cid and log_mid) else None
    if process.returncode != 0:
        from bot.utils.ui_utils import expandable_quote, html_escape

        op_esc = html_escape(_is)
        file_part = f" of <code>{html_escape(file)}</code>" if file else ""
        if _bot.e_cancel.get(_id) or (log_id and _bot.e_cancel.get(log_id)):
            cancelled = True
            reply = f"<b>❌ {op_esc} Cancelled</b>{file_part}"
            who_cancel = _bot.e_cancel.get(_id)
            who_cancel = _bot.e_cancel.get(log_id) if not who_cancel else who_cancel
            if who_cancel != user:
                canceller = await tg_gate.get_cached_user(pyro, who_cancel)
                first_n = getattr(canceller, "first_name", str(who_cancel)) if canceller else str(who_cancel)
                c_id = getattr(canceller, "id", who_cancel) if canceller else who_cancel
                reply += f' by <a href="tg://user?id={c_id}">{html_escape(first_n)}</a>'
        else:
            reply = f"<b>🚨 {op_esc} Failed</b>{file_part} {html_escape(enmoji2())}\n<i>Logs available below.</i>"
            from bot.utils.ffmpeg_errors import diagnose

            hint = diagnose(stderr, process.returncode)
            if hint:
                reply += f"\n{html_escape(hint)}"
            if _bot.report_failed_enc and user and msg:
                reportee = int(conf.OWNER.split()[0])
                chat = extract_chat_id(msg)
                if chat is not None and reportee == int(chat):
                    reportee = None

        if reportee:
            report = await tg_gate.execute(
                tele.send_message,
                reportee,
                reply,
                parse_mode="html",
                max_retries=1,
                raise_on_flood=False,
            )
        if msg:
            await edit_message(
                msg,
                reply,
                buttons=[],
                force=True,
                min_interval=0.0,
                priority=tg_gate.PRIORITY_P1_IMPORTANT,
                parse_mode="html",
            )
            await asyncio.sleep(2)

        if log_msg:
            await edit_message(
                log_msg,
                reply,
                buttons=[],
                force=True,
                min_interval=0.0,
                priority=tg_gate.PRIORITY_P1_IMPORTANT,
                parse_mode="html",
            )
        er = stderr.decode(errors="replace")
        if stdout and (out := stdout.decode(errors="replace")):
            er += "\n" + out
        error = None
        # Never reply to msg_2_delete which was already deleted above
        reply_target = msg or log_msg
        out_file = None

        def _clamped_err_html(prefix: str, raw_tail: str, max_len: int = 4000) -> str:
            body = raw_tail.strip()
            candidate = f"{prefix}{expandable_quote(body)}"
            if len(candidate) <= max_len:
                return candidate
            # Trim tail progressively so HTML entity expansion stays safely under Telegram's 4096-char limit
            cut = min(len(body), max(200, max_len - len(prefix) - 80))
            while cut > 200:
                candidate = f"{prefix}{expandable_quote(body[-cut:])}"
                if len(candidate) <= max_len:
                    return candidate
                cut = int(cut * 0.75)
            return f"{prefix}{expandable_quote(body[-200:])}"

        async def _send_error_document(target, file_path: str):
            if not target or not await file_io(os.path.isfile, file_path):
                return None
            is_pyro_target = isinstance(target, pyrogram.types.Message) or (
                hasattr(target, "reply_document") and not hasattr(target, "respond")
            )
            if is_pyro_target:
                async with tg_gate.media_upload_slot():
                    return await target.reply_document(document=file_path)
            flood_excs = tuple(
                c
                for c in (
                    errors.FloodWaitError,
                    pyro_errors.FloodWait,
                    getattr(pyro_errors, "FloodPremiumWait", None),
                )
                if c is not None
            )
            max_attempts = 2
            attempt = 0
            while attempt < max_attempts:
                attempt += 1
                try:
                    async with tg_gate.media_upload_slot():
                        return await target.reply(file=file_path, force_document=True)
                except flood_excs as fw_err:
                    wait_s = getattr(fw_err, "seconds", None)
                    if wait_s is None:
                        wait_s = getattr(fw_err, "value", 0)
                    wait_val = float(wait_s or 0)
                    await tg_gate.record_flood_wait(
                        wait_val,
                        method="media",
                        chat_id=extract_chat_id(target),
                        msg_id=extract_message_id(target),
                    )
                    if wait_val > 5.0 or attempt >= max_attempts:
                        return None
                    await asyncio.sleep(wait_val + 1.0)
            return None

        inline_err_html = None
        try:
            if len(er) > 4095 and not cancelled and reply_target:
                safe_prefix = os.path.basename(str(exe_prefix or "ffmpeg"))
                out_file = f"{safe_prefix}_{uuid.uuid4().hex[:6]}_error.txt"
                await file_io(_write_file, out_file, er)
                try:
                    error = await _send_error_document(reply_target, out_file)
                except Exception:
                    error = None
                tail = er[-3200:].strip()
                if tail and msg:
                    inline_err_html = _clamped_err_html(
                        "<b>🚨 FFmpeg Error Tail</b> (full log attached):\n",
                        tail,
                    )
                    try:
                        await reply_message(msg, inline_err_html, quote=True, parse_mode="html")
                    except Exception:
                        pass
            elif not cancelled and er and msg:
                inline_err_html = _clamped_err_html(
                    f"<b>🚨 {op_esc} Error Output:</b>\n",
                    er[-3200:].strip(),
                )
                try:
                    error = await reply_message(
                        msg,
                        inline_err_html,
                        quote=True,
                        parse_mode="html",
                    )
                except Exception:
                    error = None
            elif not cancelled and msg:
                try:
                    error = await reply_message(
                        msg,
                        "<i>Couldn't capture ffmpeg error output — check logs.</i>",
                        quote=True,
                        parse_mode="html",
                    )
                except Exception:
                    error = None
                log(er)

            if not cancelled:
                err_text = None
                if error is not None:
                    raw_text = getattr(error, "text", None)
                    err_text = getattr(raw_text, "markdown", None) or (
                        raw_text if isinstance(raw_text, str) else None
                    )
                    if err_text is None and isinstance(error, str):
                        err_text = error

                if log_msg:
                    try:
                        if out_file and await file_io(os.path.isfile, out_file):
                            await _send_error_document(log_msg, out_file)
                        elif inline_err_html:
                            await reply_message(log_msg, inline_err_html, quote=True, parse_mode="html")
                        elif err_text:
                            await tg_gate.execute(
                                log_msg.reply,
                                err_text,
                                max_retries=1,
                                max_wait=5.0,
                                raise_on_flood=False,
                            )
                    except Exception:
                        pass
                if reportee and report:
                    try:
                        if out_file and await file_io(os.path.isfile, out_file):
                            await _send_error_document(report, out_file)
                        elif inline_err_html:
                            await reply_message(report, inline_err_html, quote=True, parse_mode="html")
                        elif err_text:
                            await tg_gate.execute(
                                report.reply,
                                err_text,
                                max_retries=1,
                                max_wait=5.0,
                                raise_on_flood=False,
                            )
                    except Exception:
                        pass
        finally:
            if out_file:
                await file_io(s_remove, out_file)
    else:
        from bot.utils.ui_utils import html_escape

        op_esc = html_escape(_is)
        reply = f"<b>✅ {op_esc}</b>"
        if file:
            reply += f" of <code>{html_escape(file)}</code>"
        reply += " <b>was successful!</b>"
        if msg:
            await edit_message(
                msg,
                reply,
                buttons=[],
                force=True,
                min_interval=0.0,
                priority=tg_gate.PRIORITY_P1_IMPORTANT,
                parse_mode="html",
            )
        if log_msg:
            await edit_message(
                log_msg,
                reply,
                buttons=[],
                force=True,
                min_interval=0.0,
                priority=tg_gate.PRIORITY_P1_IMPORTANT,
                parse_mode="html",
            )


async def report_failed_download(download, msg, file, user=None):
    if not msg:
        return None
    pyro_msg = True if isinstance(msg, pyrogram.types.Message) else False
    reply = f"Download of `{file}` "
    if download.is_cancelled:
        reply += "was cancelled."
        if download.canceller is not None:
            c_obj = download.canceller if hasattr(download.canceller, "id") else None
            c_id = getattr(c_obj, "id", None) if c_obj is not None else download.canceller
            if not user or (user and c_id != user):
                if c_obj is None and isinstance(c_id, int):
                    c_obj = await tg_gate.get_cached_user(pyro, c_id)
                c_name = getattr(c_obj, "first_name", None) or str(c_id)
                reply += " by "
                if not pyro_msg:
                    reply += f"[{c_name}](tg://user?id={c_id})"
                else:
                    reply += (
                        c_obj.mention()
                        if c_obj and hasattr(c_obj, "mention")
                        else f"[{c_name}](tg://user?id={c_id})"
                    )
    else:
        from bot.workers.auto.transcode_retry import failure_playbook

        dl_meta = getattr(download, "download_error_meta", None)
        pb_record = {"reason": download.download_error, "err_type": "DOWNLOAD"}
        if isinstance(dl_meta, dict):
            for key in ("error_category", "http_status", "evidence_code"):
                val = dl_meta.get(key)
                if val not in (None, ""):
                    pb_record[key] = val
        guide = failure_playbook(pb_record)
        reply += f"failed.\n`{guide['recovery_category']}` · {guide['recovery_action']}"
    reply += "!"
    if not download.is_cancelled and user and _bot.report_failed_dl:
        reportee = int(conf.OWNER.split()[0])
        chat = extract_chat_id(msg)
        if not reportee == int(chat):
            await tg_gate.execute(tele.send_message, reportee, reply, max_retries=1, raise_on_flood=False)
    return await edit_message(
        msg,
        reply,
        buttons=[],
        force=True,
        min_interval=0.0,
        priority=tg_gate.PRIORITY_P1_IMPORTANT,
    )


async def msg_sleep_delete(message, text, edit=False, time=10, del_rep=False):
    """Reply a message, sleeps for specified time then deletes message"""
    msg = (
        await reply_message(message, text)
        if not edit
        else await edit_message(message, text)
    )
    await asyncio.sleep(time)
    if del_rep:
        await try_delete(message)
    if msg:
        await try_delete(msg)
    return msg


async def get_message_from_link(link, pyrogram=True):
    if not is_url(link):
        return None
    try:
        chat_id = link.split("/")[-2]
        chat_id = int("-100" + str(chat_id)) if chat_id.isdigit() else chat_id
        msg_id = int(link.split("/")[-1])
        if pyrogram:
            message = await pyro.get_messages(chat_id, msg_id)
        else:
            message = await tele.get_messages(chat_id, ids=msg_id)
    except Exception:
        message = None
    return message


async def enquoter(msg, rply):
    try:
        quotes = await sync_to_async(enquotes)
        await edit_message(rply, f"**{msg}**\n\n~while you wait~\n\n{quotes}")
        await asyncio.sleep(1.5)
    except Exception as _exc:
        await logger(_exc)


async def event_handler(
    event,
    function,
    client=None,
    require_args=False,
    disable_help=False,
    split_args=" ",
    default_args: str = False,
    use_default_args=False,
):
    args = (
        event.text.split(split_args, maxsplit=1)[1].strip()
        if len(event.text.split()) > 1
        else None
    )
    args = default_args if use_default_args and default_args is not False else args
    help_tuple = ("--help", "-h")
    if (
        (require_args and not args)
        or (args and args.casefold() in help_tuple)
        or (require_args and not (default_args or default_args is False))
        or (default_args in help_tuple)
    ):
        if disable_help:
            return
        return await reply_message(event, f"`{function.__doc__}`")
    await function(event, args, client)
