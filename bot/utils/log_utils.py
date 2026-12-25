import builtins
import inspect
import logging
import re
import sys
import time
import traceback
from collections import deque
from datetime import datetime
from typing import Any

from bot import conf, tele
from bot.fun.emojis import enmoji

_log_ = logging.getLogger(__name__)
_last_group_log_time = 0.0

_ERROR_RING_MAXLEN = 100
_error_ring_buffer: "deque[dict[str, Any]]" = deque(maxlen=_ERROR_RING_MAXLEN)

_LIVE_LOG_RING_MAXLEN = 250
_live_log_ring: "deque[dict[str, Any]]" = deque(maxlen=_LIVE_LOG_RING_MAXLEN)
_live_log_seq = 0

_SECRET_PATTERNS = (
    (re.compile(r"(?i)(dashboard code\s+|(?:[?&]code|challenge_id|enc_session)=)[a-z0-9_-]+"), r"\1[REDACTED]"),
    (re.compile(r"\b\d{6,14}:[A-Za-z0-9_-]{20,}\b"), "[REDACTED_BOT_TOKEN]"),
    (re.compile(r"\benc_[A-Za-z0-9]+_[A-Za-z0-9_-]{12,}\b"), "[REDACTED_API_KEY]"),
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]{8,}"), r"\1[REDACTED]"),
    (
        re.compile(
            r"(?i)((?:set-cookie|cookie|proxy-authorization|x-api-key|x-auth-[a-z0-9-]+|authorization)\s*:\s*)([^\r\n]+)"
        ),
        r"\1[REDACTED]",
    ),
    (
        re.compile(
            r"(?i)([?&](?:sig|signature|x-amz-signature|x-amz-security-token|x-amz-credential|x-goog-signature|policy|key-pair-id|hdnts|auth_key|keyapi|tgwebappdata|ex|is|hm)=)([^&\s\"'#]+)"
        ),
        r"\1[REDACTED]",
    ),
    (
        re.compile(
            r"(?i)((?:token|api[_-]?key|keyapi|password|passwd|secret|auth(?:orization)?|x-api-key|x-auth-[a-z0-9-]+|cookie|set-cookie|proxy-authorization)\s*[=:]\s*)([^\s,;\"'&]{4,})"
        ),
        r"\1[REDACTED]",
    ),
    (
        re.compile(
            r"(?i)((?:mongodb(?:\+srv)?|rediss?|postgres(?:ql)?|mysql|amqps?|ftps?|socks5h?|https?)://[^:\s/@]+:)([^@\s/]+)(@)"
        ),
        r"\1[REDACTED]\3",
    ),
)


def scrub_log_secrets(text: str) -> str:
    """Redact bot tokens, API keys, bearer secrets, headers, signed query tokens, and DB passwords."""
    cleaned = str(text or "")
    if not cleaned:
        return ""
    for pat, repl in _SECRET_PATTERNS:
        cleaned = pat.sub(repl, cleaned)
    for attr in ("BOT_TOKEN", "API_HASH", "WEB_DASHBOARD_TOKEN", "TURBO_API_KEY", "DATABASE_URL"):
        val = getattr(conf, attr, None)
        if isinstance(val, str) and len(val) >= 6 and val in cleaned:
            cleaned = cleaned.replace(val, "[REDACTED]")
    return cleaned


class _ErrorRingHandler(logging.Handler):
    """Lightweight in-memory ring buffer retaining the last 100 WARNING/ERROR/CRITICAL log records."""

    def __init__(self) -> None:
        super().__init__(level=logging.WARNING)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = record.getMessage()
            if record.exc_info and record.exc_info[1] is not None:
                exc_line = f"{record.exc_info[0].__name__}: {record.exc_info[1]}"
                if exc_line not in msg:
                    msg = f"{msg} | {exc_line}"
            clean = scrub_log_secrets(" ".join(str(msg or "").split()))
            if len(clean) > 360:
                clean = clean[:359] + "…"
            _error_ring_buffer.append(
                {
                    "ts": float(getattr(record, "created", time.time())),
                    "level": str(record.levelname or "WARNING"),
                    "logger": str(record.name or "bot"),
                    "message": clean,
                }
            )
        except Exception:
            pass


class _LiveLogRingHandler(logging.Handler):
    """Bounded 250-entry INFO/WARNING/ERROR ring buffer for real-time dashboard log streaming."""

    def __init__(self) -> None:
        super().__init__(level=logging.INFO)

    def emit(self, record: logging.LogRecord) -> None:
        global _live_log_seq
        try:
            if record.name == "aiohttp.access" and record.levelno < logging.WARNING:
                return
            msg = record.getMessage()
            if record.exc_info and record.exc_info[1] is not None:
                exc_line = f"{record.exc_info[0].__name__}: {record.exc_info[1]}"
                if exc_line not in msg:
                    msg = f"{msg} | {exc_line}"
            clean = scrub_log_secrets(" ".join(str(msg or "").split()))
            if len(clean) > 360:
                clean = clean[:359] + "…"
            _live_log_seq += 1
            _live_log_ring.append(
                {
                    "seq": _live_log_seq,
                    "ts": float(getattr(record, "created", time.time())),
                    "level": str(record.levelname or "INFO"),
                    "logger": str(record.name or "bot"),
                    "message": clean,
                }
            )
        except Exception:
            pass


class _SecretScrubFilter(logging.Filter):
    """Scrub secrets from root log records and formatted tracebacks before file/stdout handlers emit them."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
            scrubbed = scrub_log_secrets(rendered)
            if scrubbed != rendered:
                record.msg = scrubbed
                record.args = ()
            if record.exc_text:
                scrubbed_exc = scrub_log_secrets(record.exc_text)
                if scrubbed_exc != record.exc_text:
                    record.exc_text = scrubbed_exc
            elif record.exc_info and isinstance(record.exc_info, tuple) and record.exc_info[0] is not None:
                tb_text = "".join(traceback.format_exception(*record.exc_info))
                scrubbed_tb = scrub_log_secrets(tb_text)
                if scrubbed_tb != tb_text:
                    record.exc_text = scrubbed_tb.rstrip("\n")
                    record.exc_info = None
        except Exception:
            pass
        return True


def install_log_scrub_filter() -> None:
    root_logger = logging.getLogger()
    for handler in root_logger.handlers:
        if isinstance(handler, (_ErrorRingHandler, _LiveLogRingHandler)):
            continue
        if not any(isinstance(flt, _SecretScrubFilter) for flt in handler.filters):
            handler.addFilter(_SecretScrubFilter())


def _install_error_ring_handler() -> None:
    root_logger = logging.getLogger()
    has_err = any(isinstance(h, _ErrorRingHandler) for h in root_logger.handlers)
    has_live = any(isinstance(h, _LiveLogRingHandler) for h in root_logger.handlers)
    if not has_err:
        root_logger.addHandler(_ErrorRingHandler())
    if not has_live:
        root_logger.addHandler(_LiveLogRingHandler())
    install_log_scrub_filter()


_install_error_ring_handler()


def get_recent_error_logs(limit: int = 20) -> list[dict[str, Any]]:
    """Return newest `limit` WARNING/ERROR/CRITICAL entries from the 100-entry ring buffer."""
    cap = max(1, min(_ERROR_RING_MAXLEN, int(limit or 20)))
    items = list(_error_ring_buffer)
    return items[-cap:]


def clear_error_ring() -> None:
    _error_ring_buffer.clear()


def get_live_log_seq() -> int:
    return _live_log_seq


def get_recent_live_logs(
    limit: int = 100,
    *,
    level: str | None = None,
    since_seq: int = 0,
) -> list[dict[str, Any]]:
    """Return recent scrubbed INFO/WARNING/ERROR entries ordered oldest->newest."""
    if since_seq > 0 and since_seq >= _live_log_seq:
        return []
    cap = max(1, min(_LIVE_LOG_RING_MAXLEN, int(limit or 100)))
    items = list(_live_log_ring)
    if since_seq > 0:
        items = [r for r in items if int(r.get("seq", 0)) > since_seq]
    if level:
        lv = str(level).strip().upper()
        if lv == "WARN":
            lv = "WARNING"
        if lv in ("INFO", "WARNING", "ERROR", "CRITICAL"):
            if lv == "ERROR":
                items = [r for r in items if r.get("level") in ("ERROR", "CRITICAL")]
            else:
                items = [r for r in items if r.get("level") == lv]
    return items[-cap:]


def clear_live_log_ring() -> None:
    _live_log_ring.clear()


def format_error_ring_html(limit: int = 20) -> str:
    """Render the in-memory WARNING/ERROR ring buffer as a scannable Telegram HTML card."""
    from bot.utils.time_utils import get_display_tz
    from bot.utils.ui_utils import expandable_quote, html_escape

    cap = max(1, min(_ERROR_RING_MAXLEN, int(limit or 20)))
    total_buf = len(_error_ring_buffer)
    entries = get_recent_error_logs(limit=cap)
    if not entries:
        return (
            "<b>🚨 In-Memory Error &amp; Warning Ring</b>\n\n"
            "<i>Clean slate — 0 WARNING/ERROR events captured since boot.</i>"
        )

    tz = get_display_tz()
    lvl_icon = {"WARNING": "⚠️", "ERROR": "🔴", "CRITICAL": "🔥"}
    formatted_lines: list[str] = []
    budget = 3300
    used = 0
    for rec in reversed(entries):
        ts_str = datetime.fromtimestamp(float(rec["ts"]), tz=tz).strftime("%H:%M:%S")
        icon = lvl_icon.get(rec["level"], "⚠️")
        short_logger = str(rec["logger"]).rsplit(".", 1)[-1][:18]
        line = f"{icon} [{ts_str}] {rec['level']} ({short_logger}): {rec['message']}"
        if len(line) > 220:
            line = line[:219] + "…"
        esc_len = len(html_escape(line)) + 1
        if formatted_lines and (used + esc_len) > budget:
            break
        formatted_lines.append(line)
        used += esc_len

    return (
        f"<b>🚨 Recent Warnings &amp; Errors</b> "
        f"(showing newest <code>{len(formatted_lines)}</code> of <code>{total_buf}</code> in ring)\n\n"
        f"{expandable_quote(chr(10).join(formatted_lines))}\n"
        f"<i>Use <code>/logs -e [N]</code> for full file tracebacks or <code>/health</code> for live status.</i>"
    )


def get_logger_from_caller():
    """
    Walk up the call stack until you find a frame whose module name
    isn’t this one, and return a Logger for that module.
    """
    current_module = __name__
    frame = inspect.currentframe()
    # skip our own get_logger_from_caller frame
    frame = frame.f_back
    max_look_backs = 4

    while frame and max_look_backs:
        module = inspect.getmodule(frame)
        name = module.__name__ if module else None
        # first frame not in this module → the caller
        if name and name != current_module:
            return logging.getLogger(name)
        frame = frame.f_back
        max_look_backs -= 1

    # fallback if all else fails
    return logging.getLogger(current_module)


def _format_log_trace(exc_arg, e_msg):
    """Resolve message/traceback string and whether this entry represents an exception."""
    if isinstance(exc_arg, str) and not e_msg:
        e_msg = exc_arg
        exc_arg = None

    if e_msg:
        return str(e_msg), False

    if exc_arg is builtins.Exception or exc_arg is builtins.BaseException:
        if sys.exc_info()[0] is not None:
            return traceback.format_exc(), True
        return "", True

    if isinstance(exc_arg, builtins.BaseException):
        if exc_arg.__traceback__ is not None:
            return "".join(
                traceback.format_exception(type(exc_arg), exc_arg, exc_arg.__traceback__)
            ), True
        if sys.exc_info()[0] is not None:
            return traceback.format_exc(), True
        return f"{type(exc_arg).__name__}: {exc_arg}", True

    if sys.exc_info()[0] is not None:
        return traceback.format_exc(), True

    if exc_arg:
        return str(exc_arg), False

    return "", False


async def group_logger(
    Exception: Exception = None,
    e: str = None,
    critical: bool = False,
    debug: bool = False,
    error: bool = False,
    warning: bool = False,
):
    global _last_group_log_time
    if not (conf.LOG_CHANNEL and conf.LOGS_IN_CHANNEL):
        return
    from bot.utils.tg_gate import tg_gate
    if tg_gate.is_flooded(method="send"):
        return None
    now = time.time()
    if now - _last_group_log_time < 3.0:
        return None
    _last_group_log_time = now
    try:
        trace, is_exc = _format_log_trace(Exception, e)
        if critical:
            pre = "CRITICAL ERROR"
        elif debug:
            pre = "DEBUG"
        elif warning:
            pre = "WARNING"
        elif error or is_exc or not e:
            pre = "ERROR"
        else:
            pre = "INFO"

        if not trace or trace.strip() == "NoneType: None":
            return
        safe_trace = scrub_log_secrets(trace)
        msg = await tg_gate.execute(
            tele.send_message,
            conf.LOG_CHANNEL,
            f"**#{pre}\n\n⛱️ Summary of what happened:**\n`{safe_trace}`\n\n**To restict error messages to logs set the** `conf.LOGS_IN_CHANNEL` **env var to** `False`. {enmoji()}",
            max_retries=1,
            raise_on_flood=False,
        )
        return msg
    except builtins.Exception:
        _log_.error(traceback.format_exc())


def log(
    Exception: Exception = None,
    e: str = None,
    critical: bool = False,
    debug: bool = False,
    error: bool = False,
    warning: bool = False,
    logger=None,
):
    trace, is_exc = _format_log_trace(Exception, e)

    if not trace or trace.strip() == "NoneType: None":
        return

    logger = logger or get_logger_from_caller()

    if critical:
        logger.critical(trace)
    elif debug:
        logger.debug(trace)
    elif warning:
        logger.warning(trace)
    elif error or is_exc:
        logger.error(trace)
    else:
        logger.info(trace)


async def logger(
    Exception: Exception = None,
    e: str = None,
    critical: bool = False,
    debug: bool = False,
    error: bool = False,
    warning: bool = False,
):
    logger = get_logger_from_caller()
    log(Exception, e, critical, debug, error, warning, logger)
    await group_logger(Exception, e, critical, debug, error, warning)
