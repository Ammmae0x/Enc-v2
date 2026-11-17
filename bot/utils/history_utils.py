"""Persistent encode history and cumulative compression ledger (/history, /estats)."""

from __future__ import annotations

import copy
import time
from typing import Any

from bot import LOGS, asyncio
from bot.config import _bot
from bot.utils.bot_utils import hbs, time_formatter
from bot.utils.db_utils import save2db2
from bot.utils.ui_utils import expandable_quote, html_escape

MAX_HISTORY_RECORDS = 200
_history_lock: tuple[Any, asyncio.Lock] | None = None


def _get_history_lock() -> asyncio.Lock:
    global _history_lock
    cur_loop = asyncio.get_running_loop()
    if _history_lock is None or _history_lock[0] is not cur_loop:
        lock = asyncio.Lock()
        _history_lock = (cur_loop, lock)
        return lock
    return _history_lock[1]


def _coerce_nonneg_int(val: Any) -> int:
    try:
        return max(0, int(val or 0))
    except (ValueError, TypeError, OverflowError):
        return 0


def _coerce_nonneg_float(val: Any) -> float:
    try:
        return max(0.0, float(val or 0.0))
    except (ValueError, TypeError, OverflowError):
        return 0.0


def ensure_history_dict() -> dict[str, Any]:
    hist = getattr(_bot, "encode_history", None)
    if not isinstance(hist, dict):
        hist = {}
        _bot.encode_history = hist
    hist["total_jobs"] = _coerce_nonneg_int(hist.get("total_jobs"))
    hist["total_input_bytes"] = _coerce_nonneg_int(hist.get("total_input_bytes"))
    hist["total_output_bytes"] = _coerce_nonneg_int(hist.get("total_output_bytes"))
    hist["total_elapsed_s"] = _coerce_nonneg_float(hist.get("total_elapsed_s"))
    raw_records = hist.get("records")
    if isinstance(raw_records, list):
        hist["records"] = [r for r in raw_records if isinstance(r, dict)]
    else:
        hist["records"] = []
    return hist


async def record_encode_history(
    *,
    name: str,
    input_bytes: int,
    output_bytes: int,
    elapsed_s: float,
    codec: str = "",
    remuxed: bool = False,
    fallback: bool = False,
    media_seconds: float = 0.0,
    dl_seconds: float = 0.0,
    up_seconds: float = 0.0,
) -> None:
    """Append a completed encode record to the cumulative ledger and persist."""
    in_b = max(0, int(input_bytes or 0))
    out_b = max(0, int(output_bytes or 0))
    dur_s = max(0.0, float(elapsed_s or 0.0))
    m_s = max(0.0, float(media_seconds or 0.0))
    dl_s = max(0.0, float(dl_seconds or 0.0))
    up_s = max(0.0, float(up_seconds or 0.0))
    saved_pct = ((in_b - out_b) / in_b) * 100.0 if in_b > 0 else 0.0

    async with _get_history_lock():
        hist = ensure_history_dict()
        hist["total_jobs"] = _coerce_nonneg_int(hist.get("total_jobs")) + 1
        hist["total_input_bytes"] = _coerce_nonneg_int(hist.get("total_input_bytes")) + in_b
        hist["total_output_bytes"] = _coerce_nonneg_int(hist.get("total_output_bytes")) + out_b
        hist["total_elapsed_s"] = _coerce_nonneg_float(hist.get("total_elapsed_s")) + dur_s
        hist["records"].append(
            {
                "name": str(name or "output"),
                "input_bytes": in_b,
                "output_bytes": out_b,
                "saved_pct": round(saved_pct, 2),
                "encode_seconds": round(dur_s, 2),
                "media_seconds": round(m_s, 2),
                "dl_seconds": round(dl_s, 2),
                "up_seconds": round(up_s, 2),
                "codec": str(codec or ""),
                "remuxed": bool(remuxed),
                "fallback": bool(fallback),
                "timestamp": time.time(),
            }
        )
        if len(hist["records"]) > MAX_HISTORY_RECORDS:
            hist["records"] = hist["records"][-MAX_HISTORY_RECORDS:]
        snapshot = copy.deepcopy(hist)
        try:
            await save2db2(snapshot, "history")
        except Exception as exc:
            LOGS.warning("[history_utils] Failed to persist encode history: %s", exc)


def estimate_job_seconds(media_seconds: float | None = None) -> tuple[float, bool]:
    """Estimate total processing time (encode + dl/up overhead) for a queued job.

    Returns `(estimated_seconds, is_approx)`.
    """
    hist = ensure_history_dict()
    records = list(hist.get("records") or [])

    rtf_samples: list[float] = []
    overhead_samples: list[float] = []
    for rec in records[-30:]:
        if not isinstance(rec, dict):
            continue
        enc_s = _coerce_nonneg_float(rec.get("encode_seconds"))
        med_s = _coerce_nonneg_float(rec.get("media_seconds"))
        dl_s = _coerce_nonneg_float(rec.get("dl_seconds"))
        up_s = _coerce_nonneg_float(rec.get("up_seconds"))
        if med_s > 5.0 and enc_s > 0.5:
            rtf_samples.append(enc_s / med_s)
        if dl_s > 0 or up_s > 0:
            overhead_samples.append(dl_s + up_s)

    avg_overhead = sum(overhead_samples) / len(overhead_samples) if overhead_samples else 30.0
    if media_seconds is not None and media_seconds > 0:
        if rtf_samples:
            avg_rtf = sum(rtf_samples) / len(rtf_samples)
            return max(10.0, (float(media_seconds) * avg_rtf) + avg_overhead), False
        return max(15.0, (float(media_seconds) * 0.85) + avg_overhead), True

    total_jobs = _coerce_nonneg_int(hist.get("total_jobs"))
    total_elapsed = _coerce_nonneg_float(hist.get("total_elapsed_s"))
    if total_jobs > 0 and total_elapsed > 0:
        return max(15.0, (total_elapsed / total_jobs) + avg_overhead), True

    return 180.0, True


async def clear_encode_history() -> None:
    async with _get_history_lock():
        _bot.encode_history = {
            "total_jobs": 0,
            "total_input_bytes": 0,
            "total_output_bytes": 0,
            "total_elapsed_s": 0.0,
            "records": [],
        }
        snapshot = copy.deepcopy(_bot.encode_history)
        try:
            await save2db2(snapshot, "history")
        except Exception as exc:
            LOGS.warning("[history_utils] Failed to persist cleared encode history: %s", exc)


def format_history_report(limit: int = 10) -> str:
    hist = ensure_history_dict()
    total_jobs = int(hist.get("total_jobs", 0))
    total_in = int(hist.get("total_input_bytes", 0))
    total_out = int(hist.get("total_output_bytes", 0))
    total_elapsed = float(hist.get("total_elapsed_s", 0.0))
    records = list(hist.get("records") or [])

    if total_jobs <= 0 and not records:
        return "<b>📊 Encode History</b>\n\n<i>No completed encodes recorded yet.</i>"

    saved_bytes = total_in - total_out
    saved_pct = (saved_bytes / total_in) * 100.0 if total_in > 0 else 0.0
    avg_time = time_formatter(total_elapsed / max(1, total_jobs))

    lines = [
        "<b>📊 Encode Ledger &amp; Compression Stats</b>",
        f"• <b>Completed Jobs:</b> <code>{total_jobs}</code>",
        f"• <b>Total Processed:</b> <code>{html_escape(hbs(total_in))} → {html_escape(hbs(total_out))}</code>",
        f"• <b>Net Space Saved:</b> <code>{html_escape(hbs(max(0, saved_bytes)))}</code> (<code>{saved_pct:.1f}%</code>)",
        f"• <b>Avg Encode Time:</b> <code>{html_escape(avg_time)}</code>",
        "",
        f"<b>Recent Encodes (Last {min(limit, len(records))}):</b>",
    ]
    rec_lines: list[str] = []
    for idx, rec in enumerate(reversed(records[-limit:]), start=1):
        nm = str(rec.get("name") or "file")
        disp = (nm[:42] + "…") if len(nm) > 42 else nm
        in_str = hbs(_coerce_nonneg_int(rec.get("input_bytes")))
        out_str = hbs(_coerce_nonneg_int(rec.get("output_bytes")))
        try:
            pct = float(rec.get("saved_pct") or 0.0)
        except (ValueError, TypeError):
            pct = 0.0
        dur = time_formatter(_coerce_nonneg_float(rec.get("encode_seconds")))
        badges = []
        if rec.get("remuxed"):
            badges.append("⚡Remux")
        if rec.get("fallback"):
            badges.append("🔄SW")
        badge_txt = f" [{' '.join(badges)}]" if badges else ""
        rec_lines.append(
            f"{idx:>2}. {disp}{badge_txt}\n"
            f"    └ {in_str} → {out_str} ({pct:.1f}% saved, {dur})"
        )

    lines.append(expandable_quote("\n".join(rec_lines)))
    lines.append("\n<i>(Use <code>/history clear</code> to reset the ledger.)</i>")
    return "\n".join(lines)
