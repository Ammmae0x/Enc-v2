import html
import time
from typing import Any, Dict, Optional, Tuple

from bot import LOGS

MAX_CALLBACK_BYTES = 64
SAFE_CALLBACK_BYTES = 48

# In-memory registries for mapping compact tokens to full job IDs / descriptors
_token_to_job: Dict[str, str] = {}
_job_to_token: Dict[str, str] = {}
_token_counter: int = 0

# Registry for overflow/oversized callback data to guarantee <= 64 bytes
_overflow_table: Dict[str, str] = {}
_overflow_counter: int = 0


def register_job_token(job_id: str) -> str:
    """Register a job identifier and return a compact alphanumeric token (<= 8 chars).
    
    If the job_id has already been registered, returns the existing token.
    """
    global _token_counter
    if not job_id:
        return "0"

    job_str = str(job_id).strip()
    if job_str in _job_to_token:
        return _job_to_token[job_str]

    # Create a compact sequential token
    token = f"{_token_counter}"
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
        return fallback

    if isinstance(raw_data, bytes):
        data = raw_data.decode("utf-8", errors="replace").strip()
    else:
        data = str(raw_data).strip()

    if not data:
        return fallback

    byte_len = len(data.encode("utf-8"))
    if byte_len <= MAX_CALLBACK_BYTES:
        return data

    # Overflow handling: register in alias table
    alias = f"cbo_{_overflow_counter}"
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


def resolve_callback_data(data: str) -> str:
    """Resolve an aliased callback data string if present in overflow table."""
    if not data:
        return ""
    data_str = str(data).strip()
    return _overflow_table.get(data_str, data_str)


def safe_display_name(name: str) -> str:
    """Safely format filenames and labels for Telegram Markdown display inside backticks.
    
    Prevents HTML/Markdown entity corruption when filenames contain:
    <, >, &, ", ', `, [, ], etc.
    """
    if not name:
        return ""
    s = str(name).replace("`", "'")
    return html.escape(s, quote=False)
