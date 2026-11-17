"""Persistent encode history and cumulative compression ledger (/history, /estats)."""

from __future__ import annotations

import copy
import time
from typing import Any

from bot import LOGS, asyncio
from bot.config import _bot
from bot.utils.bot_utils import hbs, time_formatter
from bot.utils.db_utils import save2db2

MAX_HISTORY_RECORDS = 200
_history_lock: asyncio.Lock | None = None


def _get_history_lock() -> asyncio.Lock:
    global _history_lock
    if _history_lock is None:
        _history_lock = asyncio.Lock()
    return _history_lock


def ensure_history_dict() -> dict[str, Any]:
    hist = getattr(_bot, "encode_history", None)
    if not isinstance(hist, dict):
        hist = {}
        _bot.encode_history = hist
    hist.setdefault("total_jobs", 0)
    hist.setdefault("total_input_bytes", 0)
    hist.setdefault("total_output_bytes", 0)
    hist.setdefault("total_elapsed_s", 0.0)
    if not isinstance(hist.get("records"), list):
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
) -> None:
    """Append a completed encode record to the cumulative ledger and persist."""
    in_b = max(0, int(input_bytes or 0))
    out_b = max(0, int(output_bytes or 0))
    dur_s = max(0.0, float(elapsed_s or 0.0))
    saved_pct = ((in_b - out_b) / in_b) * 100.0 if in_b > 0 else 0.0

    async with _get_history_lock():
        hist = ensure_history_dict()
        hist["total_jobs"] = int(hist.get("total_jobs", 0)) + 1
        hist["total_input_bytes"] = int(hist.get("total_input_bytes", 0)) + in_b
        hist["total_output_bytes"] = int(hist.get("total_output_bytes", 0)) + out_b
        hist["total_elapsed_s"] = float(hist.get("total_elapsed_s", 0.0)) + dur_s
        hist["records"].append(
            {
                "name": str(name or "output"),
                "input_bytes": in_b,
                "output_bytes": out_b,
                "saved_pct": round(saved_pct, 2),
                "encode_seconds": round(dur_s, 2),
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
        return "**📊 Encode History**\n\n`No completed encodes recorded yet.`"

    saved_bytes = total_in - total_out
    saved_pct = (saved_bytes / total_in) * 100.0 if total_in > 0 else 0.0
    avg_time = time_formatter(total_elapsed / max(1, total_jobs))

    lines = [
        "**📊 Encode Ledger & Compression Stats**",
        f"• **Completed Jobs:** `{total_jobs}`",
        f"• **Total Processed:** `{hbs(total_in)} → {hbs(total_out)}`",
        f"• **Net Space Saved:** `{hbs(max(0, saved_bytes))}` (`{saved_pct:.1f}%`)",
        f"• **Avg Encode Time:** `{avg_time}`",
        "",
        f"**Recent Encodes (Last {min(limit, len(records))}):**",
    ]
    for idx, rec in enumerate(reversed(records[-limit:]), start=1):
        nm = str(rec.get("name", "file"))
        disp = (nm[:42] + "…") if len(nm) > 42 else nm
        in_str = hbs(int(rec.get("input_bytes", 0)))
        out_str = hbs(int(rec.get("output_bytes", 0)))
        pct = float(rec.get("saved_pct", 0.0))
        dur = time_formatter(float(rec.get("encode_seconds", 0.0)))
        badges = []
        if rec.get("remuxed"):
            badges.append("⚡Remux")
        if rec.get("fallback"):
            badges.append("🔄SW")
        badge_txt = f" [{' '.join(badges)}]" if badges else ""
        lines.append(
            f"`{idx:>2}.` `{disp}`{badge_txt}\n"
            f"    └ `{in_str} → {out_str}` (`{pct:.1f}%` saved, `{dur}`)"
        )

    lines.append("\n_(Use `/history clear` to reset the ledger.)_")
    return "\n".join(lines)
