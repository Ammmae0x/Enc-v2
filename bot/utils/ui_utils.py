"""Cross-client Telegram HTML & styled/copy inline UI builders (Telethon + wzgram)."""

from __future__ import annotations

import html
import math
from typing import Any, Iterable, Optional

_VALID_STYLES = frozenset({"default", "primary", "danger", "success"})
MAX_COPY_TEXT_LEN = 256


def html_escape(value: Any) -> str:
    """Escape dynamic text safely for Telegram HTML parse_mode."""
    if value is None:
        return ""
    return html.escape(str(value), quote=False)


def expandable_quote(
    content: str | Iterable[Any],
    *,
    already_escaped: bool = False,
) -> str:
    """Wrap content in Telegram `<blockquote expandable>...</>` HTML tags."""
    if isinstance(content, (list, tuple)):
        raw = "\n".join(str(x) for x in content if x is not None and str(x) != "")
    else:
        raw = "" if content is None else str(content)
    raw = raw.strip()
    if not raw:
        return ""
    body = raw if already_escaped else html_escape(raw)
    return f"<blockquote expandable>{body}</blockquote>"


def render_progress_bar(pct: Optional[float], width: int = 10) -> str:
    """Render a consistent fixed-width block progress bar using configured glyphs."""
    from bot.config import conf

    fin = getattr(conf, "FINISHED_PROGRESS_STR", "█") or "█"
    unfin = getattr(conf, "UN_FINISHED_PROGRESS_STR", "░") or "░"
    width = max(4, min(20, int(width)))
    if pct is None or not math.isfinite(float(pct)):
        return f"[{unfin * width}]"
    clamped = max(0.0, min(100.0, float(pct)))
    filled = min(width, max(0, int((clamped / 100.0) * width)))
    return f"[{fin * filled}{unfin * (width - filled)}]"


def render_transfer_card(
    *,
    title: str,
    filename: Optional[str] = None,
    source_line: Optional[str] = None,
    pct: Optional[float],
    current_str: str,
    total_str: str,
    speed_str: str,
    eta_base: str,
    eta_clock: str = "",
    elapsed_str: str = "",
    remaining_str: Optional[str] = None,
    extra_lines: Optional[list[str]] = None,
) -> str:
    """Render a consistent Telegram HTML progress card for downloads and uploads."""
    lines = [f"<b>{html_escape(title)}</b>"]
    if filename:
        lines.append(f"<code>{html_escape(filename)}</code>")
    if source_line:
        lines.append(f"<i>{html_escape(source_line)}</i>")

    pct_val = (
        max(0.0, min(100.0, float(pct)))
        if (pct is not None and math.isfinite(float(pct)))
        else None
    )
    pct_str = f"{pct_val:.1f}%" if pct_val is not None else "N/A"
    bar = render_progress_bar(pct_val, width=10)
    lines.append("")
    lines.append(f"<pre><code>{bar} {pct_str}</code></pre>")
    lines.append(
        f"<b>📦 Data:</b> <code>{html_escape(current_str)} / {html_escape(total_str)}</code>"
    )
    lines.append(f"<b>⚡ Speed:</b> <code>{html_escape(speed_str)}/s</code>")
    if remaining_str is not None:
        lines.append(f"<b>🗂 Remains:</b> <code>{html_escape(remaining_str)}</code>")
    lines.append(
        f"<b>⏳ ETA:</b> <code>{html_escape(eta_base)}</code>{html_escape(eta_clock)}"
    )
    if elapsed_str:
        lines.append(f"<b>⏱ Elapsed:</b> <code>{html_escape(elapsed_str)}</code>")
    if extra_lines:
        quote = expandable_quote(extra_lines)
        if quote:
            lines.append(quote)
    return "\n".join(lines)


def _normalize_style(style: Optional[str]) -> Optional[str]:
    if not style:
        return None
    low = str(style).strip().lower()
    if low == "default":
        return None
    if low in ("primary", "danger", "success"):
        return low
    raise ValueError(f"Unsupported button style: {style!r}")


def ui_button(
    text: str,
    *,
    data: Any = None,
    url: Optional[str] = None,
    copy_text: Optional[str] = None,
    style: Optional[str] = None,
    icon: Optional[int] = None,
) -> Any:
    """Create a Telethon button preserving Layer 227+ style, custom emoji icon, or copy_text.

    Returned objects work directly with Telethon AND adapt cleanly through
    `convert_buttons_to_pyrogram()` / `convert_buttons_to_telethon()`.
    """
    from telethon import Button
    from telethon.tl import types as tl_types

    norm_style = _normalize_style(style)
    icon_id = int(icon) if icon is not None else None

    if copy_text is not None:
        copy_str = str(copy_text)
        if not copy_str or len(copy_str) > MAX_COPY_TEXT_LEN:
            return None
        copy_cls = getattr(tl_types, "KeyboardButtonCopy", None)
        if copy_cls is None:
            return None
        get_style = getattr(Button, "_get_style", None)
        style_obj = (
            get_style(norm_style, icon_id)
            if (callable(get_style) and (norm_style is not None or icon_id is not None))
            else None
        )
        try:
            if style_obj is not None:
                return copy_cls(text=str(text), copy_text=copy_str, style=style_obj)
            return copy_cls(text=str(text), copy_text=copy_str)
        except TypeError:
            try:
                return copy_cls(text=str(text), copy_text=copy_str)
            except Exception:
                return None

    if url is not None:
        try:
            return Button.url(str(text), url=str(url), style=norm_style, icon=icon_id)
        except TypeError:
            return Button.url(str(text), url=str(url))

    try:
        return Button.inline(str(text), data=data, style=norm_style, icon=icon_id)
    except TypeError:
        return Button.inline(str(text), data=data)


def build_copy_buttons(
    text: str,
    copy_text: Optional[str],
    *,
    style: Optional[str] = "primary",
) -> Optional[list[list[Any]]]:
    """Build a single-row inline keyboard with a copy button, or None if payload exceeds 256 chars."""
    btn = ui_button(text, copy_text=copy_text, style=style)
    return [[btn]] if btn is not None else None


def clamp_telegram_caption(text: Optional[str], max_utf16: int = 1024) -> Optional[str]:
    """Clamp a Telegram media caption to ``max_utf16`` UTF-16 code units."""
    if text is None:
        return None
    s = str(text)
    if len(s.encode("utf-16-le")) // 2 <= max_utf16:
        return s
    if max_utf16 <= 1:
        return "…"[:max_utf16]
    target = max_utf16 - 1  # reserve 1 UTF-16 unit for ellipsis
    lo, hi = 0, len(s)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if len(s[:mid].encode("utf-16-le")) // 2 <= target:
            lo = mid
        else:
            hi = mid - 1
    return s[:lo].rstrip() + "…"
