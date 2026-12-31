"""Bounded processing summaries and batch-scoped Telegram retry controls."""

from collections import OrderedDict
from html import escape
from secrets import token_urlsafe
import time

from bot.utils.intel_settings import get_runtime_flag

_RUNS = OrderedDict()
_RETRIES = OrderedDict()
_RUN_LIMIT = 48
_DISPLAY_LIMIT = 12
_FAILED_LIMIT = 512
_RETRY_TTL = 24 * 3600


def record(queue_id, *, batch, ok, name, input_bytes, output_bytes):
    if not get_runtime_flag("batch_completion_digest") or not isinstance(queue_id, tuple):
        return
    key = queue_id if batch else (queue_id[0], None)
    run = _RUNS.setdefault(key, {
        "start": time.monotonic(), "ok": 0, "failed": 0, "saved": 0,
        "pct_total": 0.0, "measured": 0, "rows": [], "failures": set(),
    })
    _RUNS.move_to_end(key)
    while len(_RUNS) > _RUN_LIMIT:
        _RUNS.popitem(last=False)
    run["ok" if ok else "failed"] += 1
    if ok and input_bytes > 0 and output_bytes > 0:
        saved = input_bytes - output_bytes
        run["saved"] += saved
        run["pct_total"] += saved / input_bytes * 100
        run["measured"] += 1
    if len(run["rows"]) < _DISPLAY_LIMIT:
        run["rows"].append((ok, str(name or "Item")[:90]))
    if not ok and len(run["failures"]) < _FAILED_LIMIT:
        run["failures"].add(queue_id)


def render(run):
    seconds = max(0, int(time.monotonic() - run["start"]))
    hours, seconds = divmod(seconds, 3600)
    minutes, seconds = divmod(seconds, 60)
    values = [
        "<b>Batch complete</b>",
        f"Completed <b>{run['ok']}</b> · Failed <b>{run['failed']}</b>",
        f"Elapsed <code>{hours}:{minutes:02}:{seconds:02}</code>",
    ]
    if run["measured"]:
        values.append(
            f"Net saved <b>{run['saved'] / 1024**3:.2f} GiB</b> · "
            f"Average reduction <b>{run['pct_total'] / run['measured']:.1f}%</b>"
        )
    rows = [f"{'✓' if ok else '✗'} {escape(name)}" for ok, name in run["rows"]]
    remaining = run["ok"] + run["failed"] - len(rows)
    if remaining:
        rows.append(f"… and {remaining} more")
    if rows:
        values.append("<blockquote expandable>" + "\n".join(rows) + "</blockquote>")
    return "\n".join(values)


def retry_ids(token):
    expiration, ids = _RETRIES.get(token, (0, None))
    return ids if expiration > time.monotonic() else None


async def send(chat_id, *, batch_id=None):
    from bot.workers.auto.transcode_delivery import _send_final_recap
    from bot.utils.msg_utils import ui_button

    key = batch_id or (chat_id, None)
    run = _RUNS.get(key)
    if not get_runtime_flag("batch_completion_digest") or not run or run.get("recap_sending"):
        return False
    buttons = []
    if run["failures"]:
        token = token_urlsafe(9)
        _RETRIES[token] = (time.monotonic() + _RETRY_TTL, frozenset(run["failures"]))
        while len(_RETRIES) > _RUN_LIMIT:
            _RETRIES.popitem(last=False)
        buttons.append([ui_button("Retry failed", data=f"fail_batch_{token}")])
    if not await _send_final_recap(chat_id, render(run), buttons, run):
        if buttons:
            _RETRIES.pop(token, None)
        return False
    _RUNS.pop(key, None)
    return True


async def send_drained():
    for chat_id, batch_ref in tuple(_RUNS):
        if batch_ref is None:
            await send(chat_id)
