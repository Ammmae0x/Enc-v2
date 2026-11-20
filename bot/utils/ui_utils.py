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


def _fmt_size_compact(n_bytes: int) -> str:
    b = max(0, int(n_bytes or 0))
    if b >= 1024**3:
        return f"{b / (1024**3):.2f} GiB"
    if b >= 1024**2:
        return f"{b / (1024**2):.1f} MiB"
    if b >= 1024:
        return f"{b / 1024:.1f} KiB"
    return f"{b} B"


def _fmt_profile_video(prof: Optional[dict[str, Any]]) -> str:
    if not isinstance(prof, dict) or not prof:
        return "unknown"
    vcodec = str(prof.get("vcodec") or "?").upper()
    w = int(prof.get("width") or 0)
    h = int(prof.get("height") or 0)
    res = f"{w}x{h}" if (w > 0 and h > 0) else "?"
    bits = int(prof.get("bit_depth") or 0)
    trc = str(prof.get("color_transfer") or "").lower()
    dyn = "HDR10" if trc in ("smpte2084", "pq") else ("HLG" if trc in ("arib-std-b67", "hlg") else "SDR")
    vbps = float(prof.get("vbitrate_bps") or prof.get("bitrate_bps") or 0.0)
    kbps = f"{int(round(vbps / 1000.0))} kbps" if vbps > 0 else ""
    parts = [vcodec, res]
    if bits > 0:
        parts.append(f"{bits}-bit")
    parts.append(dyn)
    if kbps:
        parts.append(kbps)
    return " · ".join(parts)


def _fmt_profile_tracks(prof: Optional[dict[str, Any]]) -> str:
    if not isinstance(prof, dict) or not prof:
        return "?"
    a_list = prof.get("audio_tracks") or []
    s_list = prof.get("subtitle_tracks") or []
    a_langs = [str(a.get("language") or "und").lower() for a in a_list[:3]]
    a_desc = f"{len(a_list)}A" + (f"({','.join(a_langs)})" if a_langs else "")
    s_desc = f"{len(s_list)}S"
    return f"{a_desc} / {s_desc}"


def format_encode_diff(
    in_profile: Optional[dict[str, Any]],
    out_profile: Optional[dict[str, Any]],
    *,
    input_bytes: int,
    output_bytes: int,
    elapsed_s: float = 0.0,
    filename: str = "",
    mode_note: str = "",
    as_card: bool = False,
) -> str:
    """Build a compact Before -> After encoding diff string (zero extra ffprobe calls)."""
    in_b = max(0, int(input_bytes or 0))
    out_b = max(0, int(output_bytes or 0))
    delta_pct = ((out_b - in_b) / in_b) * 100.0 if in_b > 0 else 0.0
    ratio = (in_b / out_b) if (in_b > 0 and out_b > 0) else 0.0
    ratio_str = f", {ratio:.2f}x smaller" if ratio >= 1.05 else ""
    dur = float((in_profile or {}).get("duration") or (out_profile or {}).get("duration") or 0.0)
    el_s = max(0.0, float(elapsed_s or 0.0))
    spd_str = f" ({dur / el_s:.2f}x realtime)" if (dur > 0 and el_s > 0.5) else ""

    lines = [
        f"Video:  {_fmt_profile_video(in_profile)}  →  {_fmt_profile_video(out_profile)}",
        f"Tracks: {_fmt_profile_tracks(in_profile)}  →  {_fmt_profile_tracks(out_profile)}",
        f"Size:   {_fmt_size_compact(in_b)} → {_fmt_size_compact(out_b)} ({delta_pct:+.1f}%{ratio_str}){spd_str}",
    ]
    if mode_note:
        lines.append(f"Notes:  {mode_note}")

    if not as_card:
        return "\n".join(lines)

    hdr = f"<b>🔍 Encode Diff</b>"
    if filename:
        hdr += f"\n<code>{html_escape(filename[:110])}</code>"
    return f"{hdr}\n\n<pre><code>{html_escape(chr(10).join(lines))}</code></pre>"
