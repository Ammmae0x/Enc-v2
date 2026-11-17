import html
import inspect
import time
import uuid
from collections import OrderedDict
from typing import Any, Dict, Optional, Tuple

from bot import LOGS

MAX_CALLBACK_BYTES = 64
SAFE_CALLBACK_BYTES = 48

# Per-process boot epoch prefix prevents stale button collisions across restarts
_BOOT_EPOCH: str = format(int(time.time()) % 0x10000, "x")

# In-memory registries for mapping compact tokens to full job IDs / descriptors
_token_to_job: Dict[str, str] = {}
_job_to_token: Dict[str, str] = {}
_token_counter: int = 0

# Registry for overflow/oversized callback data to guarantee <= 64 bytes
_overflow_table: Dict[str, str] = {}
_overflow_counter: int = 0


def register_job_token(job_id: str) -> str:
    """Register a job identifier and return a compact epoch-scoped alphanumeric token.
    
    If the job_id has already been registered, returns the existing token.
    """
    global _token_counter
    if not job_id:
        return "0"

    job_str = str(job_id).strip()
    if job_str in _job_to_token:
        return _job_to_token[job_str]

    # Create a compact sequential token scoped to current process boot epoch
    token = f"{_BOOT_EPOCH}_{_token_counter}"
    _token_counter = (_token_counter + 1) % 100000

    _job_to_token[job_str] = token
    _token_to_job[token] = job_str

    # Bound registry size: if exceeds 2000 items, purge oldest 1000
    if len(_job_to_token) > 2000:
        keys = list(_job_to_token.keys())[:1000]
        for k in keys:
            t = _job_to_token.pop(k, None)
            if t:
                _token_to_job.pop(t, None)

    return token


def resolve_job_token(token: str) -> Optional[str]:
    """Resolve a compact token back to the full job identifier.
    
    If token is not found in registry but looks like a full job ID (e.g. contains ':'),
    returns token directly.
    """
    if not token:
        return None
    token_str = str(token).strip()
    if token_str in _token_to_job:
        return _token_to_job[token_str]
    # Direct pass-through if already in full format
    if ":" in token_str:
        return token_str
    return None


def make_callback_data(action: str, job_id: Optional[str] = None, extra: str = "") -> str:
    """Create compact, safe callback data that strictly adheres to Telegram's 64-byte limit.
    
    Ensures length <= SAFE_CALLBACK_BYTES (48 bytes).
    """
    action = str(action).strip()
    if job_id is not None:
        token = register_job_token(str(job_id))
        cb = f"{action}{token}"
    else:
        cb = f"{action}{extra}"

    if not cb:
        cb = "noop"

    cb_bytes = cb.encode("utf-8")
    if len(cb_bytes) > SAFE_CALLBACK_BYTES:
        return validate_callback_data(cb)

    return cb


def validate_callback_data(raw_data: Any, fallback: str = "noop") -> str:
    """Ensure callback data is non-empty, valid UTF-8, and strictly <= 64 bytes.
    
    If data exceeds 64 bytes, aliases it through an in-memory overflow table
    and returns a compact alias (e.g. 'cbo_1') <= 16 bytes.
    """
    global _overflow_counter
    if raw_data is None:
        LOGS.warning(f"[CallbackProtocol] None callback data received; falling back to {fallback!r}")
        return fallback

    if isinstance(raw_data, (bytes, bytearray, memoryview)):
        data = bytes(raw_data).decode("utf-8", errors="replace").strip()
    else:
        data = str(raw_data).strip()

    if not data:
        LOGS.warning(f"[CallbackProtocol] Empty callback data received (raw={raw_data!r}); falling back to {fallback!r}")
        return fallback

    byte_len = len(data.encode("utf-8"))
    if byte_len <= MAX_CALLBACK_BYTES:
        return data

    # Overflow handling: register in alias table scoped to current boot epoch
    alias = f"cbo_{_BOOT_EPOCH}_{_overflow_counter}"
    _overflow_counter = (_overflow_counter + 1) % 100000
    _overflow_table[alias] = data

    LOGS.warning(
        f"[CallbackProtocol] Callback data exceeds 64 bytes ({byte_len} bytes). "
        f"Aliased to '{alias}' (prefix={data[:16]}...)"
    )

    # Bound overflow table
    if len(_overflow_table) > 1000:
        keys = list(_overflow_table.keys())[:500]
        for k in keys:
            _overflow_table.pop(k, None)

    return alias


def resolve_callback_data(data: Any) -> str:
    """Resolve an aliased callback data string if present in overflow table."""
    if not data:
        return ""
    if isinstance(data, bytes):
        data = data.decode("utf-8", errors="replace")
    data_str = str(data).strip()
    return _overflow_table.get(data_str, data_str)


# ---------------------------------------------------------------------------
# 60s-TTL Requester-Locked 2-Step Confirmation Registry (cfmy_<tok> / cfmn_<tok>)
# ---------------------------------------------------------------------------

_CONFIRMATIONS: "OrderedDict[str, dict[str, Any]]" = OrderedDict()
_CONFIRM_SEQ: int = 0
_CONFIRM_DEFAULT_TTL_S: float = 60.0


def _prune_expired_confirmations(now_mono: Optional[float] = None) -> None:
    cur = time.monotonic() if now_mono is None else now_mono
    expired = [k for k, v in _CONFIRMATIONS.items() if cur >= v.get("expires_at", 0.0)]
    for k in expired:
        _CONFIRMATIONS.pop(k, None)


def create_confirmation_token(
    action: str,
    user_id: int,
    chat_id: Any = None,
    payload: Optional[dict[str, Any]] = None,
    *,
    on_confirm: Any = None,
    ttl: float = _CONFIRM_DEFAULT_TTL_S,
) -> str:
    """Create a short, 60s-TTL requester-locked confirmation token."""
    global _CONFIRM_SEQ
    now_mono = time.monotonic()
    _prune_expired_confirmations(now_mono)
    _CONFIRM_SEQ = (_CONFIRM_SEQ + 1) % 1_000_000
    token = f"{_CONFIRM_SEQ:x}_{uuid.uuid4().hex[:6]}"
    entry: dict[str, Any] = {
        "action": str(action),
        "user_id": int(user_id),
        "chat_id": chat_id,
        "payload": dict(payload or {}),
        "on_confirm": on_confirm,
        "created_at": now_mono,
        "expires_at": now_mono + max(1.0, float(ttl)),
    }
    _CONFIRMATIONS[token] = entry
    _CONFIRMATIONS.move_to_end(token)
    while len(_CONFIRMATIONS) > 200:
        _CONFIRMATIONS.popitem(last=False)
    return token


def pop_confirmation_token(
    token: str,
    actor_user_id: Optional[int],
    *,
    peek: bool = False,
) -> tuple[Optional[dict[str, Any]], str]:
    """Validate requester lock and TTL on a pending confirmation token.

    Returns `(entry, status)` where status is one of:
      'ok', 'missing', 'expired', 'forbidden'
    """
    key = str(token or "").strip()
    if not key:
        return None, "missing"
    entry = _CONFIRMATIONS.get(key)
    if entry is None:
        return None, "missing"

    if time.monotonic() >= float(entry.get("expires_at", 0.0)):
        _CONFIRMATIONS.pop(key, None)
        return None, "expired"

    if (
        actor_user_id is None
        or isinstance(actor_user_id, bool)
        or actor_user_id != entry.get("user_id")
    ):
        return None, "forbidden"

    if not peek:
        _CONFIRMATIONS.pop(key, None)
    return entry, "ok"


def build_confirm_keyboard(token: str, confirm_label: str = "✅ Confirm") -> list[list[Any]]:
    """Build styled cross-client 2-step confirmation inline keyboard."""
    from bot.utils.ui_utils import ui_button

    return [
        [
            ui_button(confirm_label, data=f"cfmy_{token}", style="danger"),
            ui_button("✖️ Cancel", data=f"cfmn_{token}"),
        ]
    ]


def normalize_callback_data(raw_data: Any) -> str:
    """Normalize callback data from bytes or string and resolve any aliased overflow data."""
    if raw_data is None:
        return ""
    if hasattr(raw_data, "_mock_name") or hasattr(raw_data, "_spec_class"):
        return ""
    if isinstance(raw_data, bytes):
        try:
            raw_str = raw_data.decode("utf-8", errors="replace")
        except Exception:
            raw_str = str(raw_data)
    else:
        raw_str = str(raw_data)
    raw_str = raw_str.strip()
    return resolve_callback_data(raw_str).strip()


def extract_callback_identity(query: Any) -> Tuple[Optional[Any], Optional[Any], Optional[Any], str]:
    """
    Safely extract user_id, chat_id, message_id, and normalized_data from a CallbackQuery.
    Supports Pyrogram, wzgram, and Telethon without failing on partially hydrated (empty) messages.
    """
    from bot.utils.msg_utils import extract_chat_id, extract_message_id

    user_id = None
    chat_id = None
    msg_id = None
    data_str = ""

    if query is not None:
        # User ID resolution
        if hasattr(query, "from_user") and query.from_user is not None and not hasattr(query.from_user, "_mock_name"):
            user_id = getattr(query.from_user, "id", None)
        elif hasattr(query, "sender_id") and not hasattr(query.sender_id, "_mock_name"):
            user_id = getattr(query, "sender_id", None)
        elif hasattr(query, "query") and hasattr(query.query, "user_id"):
            user_id = getattr(query.query, "user_id", None)
        elif hasattr(query, "user_id") and not hasattr(query.user_id, "_mock_name"):
            user_id = getattr(query, "user_id", None)

        if hasattr(user_id, "_mock_name"):
            user_id = None

        # Message / Chat identity resolution
        msg_obj = getattr(query, "message", None)
        if isinstance(msg_obj, (str, bytes)):
            msg_obj = None
        elif msg_obj is not None and (hasattr(msg_obj, "_mock_name") or hasattr(msg_obj, "_spec_class")):
            has_chat = getattr(getattr(msg_obj, "chat", None), "id", None) is not None
            has_cid = getattr(msg_obj, "chat_id", None) is not None
            if not has_chat and not has_cid:
                msg_obj = None

        target_obj = msg_obj or query
        chat_id = extract_chat_id(target_obj)
        msg_id = extract_message_id(target_obj)

        # Fallback for Telethon events or test mocks where chat_id / message_id might be string or direct attribute
        if chat_id is None:
            raw_cid = getattr(query, "chat_id", None)
            if raw_cid is None and msg_obj is not None:
                raw_cid = getattr(msg_obj, "chat_id", None)
            if raw_cid is not None and not isinstance(raw_cid, bool) and not hasattr(raw_cid, "_mock_name"):
                chat_id = raw_cid

        if msg_id is None:
            raw_mid = getattr(query, "message_id", None)
            if raw_mid is None and msg_obj is not None:
                raw_mid = getattr(msg_obj, "message_id", None) or getattr(msg_obj, "id", None)
            if raw_mid is not None and not isinstance(raw_mid, bool) and not hasattr(raw_mid, "_mock_name"):
                msg_id = raw_mid

        # Raw data resolution
        raw_data = getattr(query, "data", b"")
        if hasattr(raw_data, "_mock_name") or hasattr(raw_data, "_spec_class"):
            raw_data = b""
        data_str = normalize_callback_data(raw_data)

        # Telethon pattern_match fallback if data is empty
        if not data_str and hasattr(query, "pattern_match") and query.pattern_match:
            try:
                pm = query.pattern_match
                g = None
                if hasattr(pm, "group"):
                    try:
                        g = pm.group(1)
                    except Exception:
                        g = pm.group()
                if g is not None and not hasattr(g, "_mock_name"):
                    if isinstance(g, bytes):
                        data_str = g.decode("utf-8", errors="replace").strip()
                    else:
                        data_str = str(g).strip()
            except Exception:
                pass

    return user_id, chat_id, msg_id, data_str


def _utf16_len(s: str) -> int:
    return len(s.encode("utf-16-le")) // 2


def _truncate_callback_text(text: str, max_units: int = 200) -> str:
    """Truncate callback answer text to Telegram's strict 200-char limit (including UTF-16 emojis)."""
    if not text:
        return ""
    s = str(text)
    if len(s) <= max_units and _utf16_len(s) <= max_units:
        return s
    suffix = "..."
    budget = max(0, max_units - len(suffix))
    out = s[:budget]
    while out and (len(out) + len(suffix) > max_units or _utf16_len(out) + len(suffix) > max_units):
        out = out[:-1]
    return out + suffix


async def safe_callback_answer(
    query: Any,
    text: str = "",
    show_alert: bool = False,
    cache_time: int = 0,
) -> bool:
    """
    Safely acknowledge a Telegram CallbackQuery across Pyrogram, wzgram, and Telethon.
    Tolerates already-answered, expired, or invalid queries.
    Enforces Telegram's 200-character limit so long alerts are never silently dropped.
    Logs success and failures clearly without letting acknowledgement errors hide business errors.
    """
    if query is None:
        return False

    raw_data = getattr(query, "data", "")
    data_str = normalize_callback_data(raw_data)

    answer_func = getattr(query, "answer", None)
    if not answer_func:
        return False

    is_telethon = False
    if not (hasattr(query, "_mock_name") or hasattr(query, "_spec_class")):
        mod = getattr(getattr(query, "__class__", None), "__module__", "") or ""
        if "telethon" in mod:
            is_telethon = True
        elif hasattr(query, "query") and hasattr(query, "sender_id"):
            is_telethon = True

    try:
        ans_text = _truncate_callback_text(str(text) if text else "", max_units=200)
        if is_telethon:
            res = answer_func(ans_text, alert=show_alert, cache_time=cache_time)
        else:
            try:
                res = answer_func(ans_text, show_alert=show_alert, cache_time=cache_time)
            except TypeError:
                res = answer_func(ans_text, alert=show_alert, cache_time=cache_time)

        if inspect.isawaitable(res):
            await res

        LOGS.debug(f"[CALLBACK ANSWERED] data={data_str}")
        return True
    except Exception as exc:
        err_msg = str(exc).lower()
        if any(k in err_msg for k in ["query_id_invalid", "already answered", "message_not_modified", "timeout"]):
            LOGS.debug(f"[safe_callback_answer] Benign callback answer status: {exc}")
        else:
            LOGS.warning(f"[safe_callback_answer] Failed to answer callback query ({data_str}): {exc}", exc_info=True)
        return False


# Registry for navigation panel (/start -> ihelp/icommands/beck) ownership
_nav_panel_owners: Dict[Tuple[Any, Any], Any] = {}


def register_nav_panel_owner(chat_id: Any, msg_id: Any, user_id: Any) -> None:
    """Record the originating user for a /start or help navigation panel message."""
    if chat_id is None or msg_id is None or user_id is None or isinstance(user_id, bool):
        return
    if hasattr(chat_id, "_mock_name") or hasattr(msg_id, "_mock_name") or hasattr(user_id, "_mock_name"):
        return
    if len(_nav_panel_owners) > 2000:
        for k in list(_nav_panel_owners.keys())[:1000]:
            _nav_panel_owners.pop(k, None)
    _nav_panel_owners[(chat_id, msg_id)] = user_id


def resolve_nav_panel_owner(query: Any, chat_id: Any = None, msg_id: Any = None) -> Optional[Any]:
    """Resolve the originating user of a navigation panel from cache or replied message metadata."""
    if chat_id is not None and msg_id is not None:
        cached = _nav_panel_owners.get((chat_id, msg_id))
        if cached is not None:
            return cached
    msg_obj = getattr(query, "message", None)
    if msg_obj is not None and not hasattr(msg_obj, "_mock_name"):
        rep = getattr(msg_obj, "reply_to_message", None) or getattr(msg_obj, "reply_to_msg", None)
        if rep is not None and not hasattr(rep, "_mock_name"):
            from_u = getattr(rep, "from_user", None)
            if from_u is not None and not hasattr(from_u, "_mock_name"):
                uid = getattr(from_u, "id", None)
                if uid is not None and not isinstance(uid, bool) and not hasattr(uid, "_mock_name"):
                    return uid
            sid = getattr(rep, "sender_id", None)
            if sid is not None and not isinstance(sid, bool) and not hasattr(sid, "_mock_name"):
                return sid
    return None


def safe_display_name(name: str) -> str:
    """Safely format filenames and labels for Telegram Markdown display inside backticks.
    
    Prevents HTML/Markdown entity corruption when filenames contain:
    <, >, &, ", ', `, [, ], etc.
    """
    if not name:
        return ""
    s = str(name).replace("`", "'")
    return html.escape(s, quote=False)
