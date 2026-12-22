"""Cross-client Telegram HTML & styled/copy inline UI builders (Telethon + wzgram)."""

from __future__ import annotations

import html
import math
import re
from collections.abc import Iterable
from typing import Any

_VALID_STYLES = frozenset({"default", "primary", "danger", "success"})
MAX_COPY_TEXT_LEN = 256

_TG_HTML_TAG_RE = re.compile(
    r"</?(?:b|strong|i|em|u|ins|s|strike|del|code|pre|blockquote|tg-spoiler|tg-emoji|span|a)(?:\s+[^<>]*)?/?>",
    re.IGNORECASE,
)
_HTML_TOKEN_RE = re.compile(
    r"</?[a-zA-Z][a-zA-Z0-9-]*(?:\s+[^<>]*)?/?>|&(?:#\d+|#x[0-9a-fA-F]+|[a-zA-Z][a-zA-Z0-9]*);"
)
_VOID_HTML_TAGS = frozenset({"br", "hr", "img", "wbr"})


def html_escape(value: Any, *, quote: bool = False) -> str:
    """Escape dynamic text safely for Telegram HTML parse_mode."""
    if value is None:
        return ""
    return html.escape(str(value), quote=quote)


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


def render_progress_bar(pct: float | None, width: int = 10) -> str:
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
    filename: str | None = None,
    source_line: str | None = None,
    pct: float | None,
    current_str: str,
    total_str: str,
    speed_str: str,
    eta_base: str,
    eta_clock: str = "",
    elapsed_str: str = "",
    remaining_str: str | None = None,
    extra_lines: list[str] | None = None,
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
    # Do not display completion while the progress bar is still incomplete.
    display_pct = min(pct_val, 99.9) if pct_val is not None and pct_val < 100.0 else pct_val
    pct_str = f"{display_pct:.1f}%" if display_pct is not None else "N/A"
    bar = render_progress_bar(pct_val, width=10)
    lines.append("")
    lines.append(f"<pre><code>{bar} {pct_str}</code></pre>")
    lines.append(
        f"<b>📦 Data:</b> <code>{html_escape(current_str or '0 B')} / {html_escape(total_str or 'Unknown')}</code>"
    )
    speed = str(speed_str or "").strip()
    speed_display = f"{speed}/s" if speed.casefold() not in {"", "-", "—", "n/a", "unknown"} else "N/A"
    lines.append(f"<b>⚡ Speed:</b> <code>{html_escape(speed_display)}</code>")
    if remaining_str is not None:
        lines.append(f"<b>🗂 Remains:</b> <code>{html_escape(remaining_str or '0 B')}</code>")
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


def _normalize_style(style: str | None) -> str | None:
    if not style:
        return None
    low = str(style).strip().lower()
    if low == "default":
        return None
    if low in ("primary", "danger", "success"):
        return low
    raise ValueError(f"Unsupported button style: {style!r}")


def _iter_button_layers(btn: Any):
    """Yield outer button, wrapped `.button` layers, and Telethon 1.46+ `.type` objects."""
    if btn is None:
        return
    layers = []
    seen = set()
    cur = btn
    while cur is not None and id(cur) not in seen and len(layers) < 5:
        seen.add(id(cur))
        layers.append(cur)
        cur = getattr(cur, "button", None)
    for obj in list(layers):
        btn_type = getattr(obj, "type", None)
        if btn_type is not None and id(btn_type) not in seen:
            seen.add(id(btn_type))
            layers.append(btn_type)
    for obj in layers:
        yield obj


def get_button_text(btn: Any) -> str:
    """Return a button's display label across Telethon <1.46, 1.46+, and Pyrogram."""
    for src in _iter_button_layers(btn):
        val = getattr(src, "text", None)
        if val is not None:
            return str(val)
    return ""


def get_button_data(btn: Any) -> Any:
    """Return raw callback data (`bytes` or `str`) across Telethon <1.46, 1.46+, and Pyrogram."""
    for src in _iter_button_layers(btn):
        for attr in ("data", "callback_data"):
            val = getattr(src, attr, None)
            if val is not None and val != b"" and val != "":
                return val
    return None


def get_button_data_str(btn: Any) -> str:
    """Return decoded UTF-8 callback data string for a button, or `""`."""
    val = get_button_data(btn)
    if val is None:
        return ""
    if isinstance(val, (bytes, bytearray, memoryview)):
        return bytes(val).decode("utf-8", errors="replace")
    return str(val)


def get_button_copy_text(btn: Any) -> str | None:
    """Return copy-to-clipboard text across Telethon <1.46, 1.46+, and Pyrogram."""
    for src in _iter_button_layers(btn):
        val = getattr(src, "copy_text", None)
        if val is not None:
            inner = getattr(val, "text", getattr(val, "copy_text", val))
            if inner is not None and inner != "":
                return str(inner)
    return None


def get_button_url(btn: Any) -> str | None:
    """Return button URL across Telethon <1.46, 1.46+, and Pyrogram."""
    for src in _iter_button_layers(btn):
        val = getattr(src, "url", None)
        if val is not None and val != "":
            return str(val)
    return None


def build_telethon_copy_button(
    text: str,
    copy_text: str,
    *,
    style: str | None = None,
    icon: int | None = None,
) -> Any:
    """Build a Telethon copy button across both Telethon 1.46+ and <1.46 schemas."""
    copy_str = str(copy_text)
    if not copy_str or len(copy_str) > MAX_COPY_TEXT_LEN:
        return None

    from bot.utils.pyro_compat import Button
    from bot.utils.pyro_compat import types as tl_types

    norm_style = _normalize_style(style) if isinstance(style, str) else None
    icon_id = int(icon) if icon is not None else None
    get_style = getattr(Button, "_get_style", None)
    if style is not None and not isinstance(style, str) and icon_id is None:
        style_obj = style
    else:
        style_obj = (
            get_style(norm_style, icon_id)
            if (callable(get_style) and (norm_style is not None or icon_id is not None))
            else None
        )

    inline_cls = getattr(tl_types, "KeyboardInlineButton", None)
    copy_type_cls = getattr(tl_types, "InlineButtonTypeCopy", None)
    if inline_cls is not None and copy_type_cls is not None:
        try:
            type_obj = copy_type_cls(copy_text=copy_str)
            if style_obj is not None:
                return inline_cls(text=str(text), type=type_obj, style=style_obj)
            return inline_cls(text=str(text), type=type_obj)
        except TypeError:
            try:
                return inline_cls(text=str(text), type=copy_type_cls(copy_text=copy_str))
            except Exception:
                return None
        except Exception:
            return None

    copy_cls = getattr(tl_types, "KeyboardButtonCopy", None)
    if copy_cls is None:
        return None
    try:
        if style_obj is not None:
            return copy_cls(text=str(text), copy_text=copy_str, style=style_obj)
        return copy_cls(text=str(text), copy_text=copy_str)
    except TypeError:
        try:
            return copy_cls(text=str(text), copy_text=copy_str)
        except Exception:
            return None
    except Exception:
        return None


def ui_button(
    text: str,
    *,
    data: Any = None,
    url: str | None = None,
    copy_text: str | None = None,
    style: str | None = None,
    icon: int | None = None,
) -> Any:
    """Create a Telegram button preserving Layer 227+ style, custom emoji icon, or copy_text.

    Returned objects use wzgram raw types and adapt through
    `convert_buttons_to_pyrogram()` / `convert_buttons_to_telethon()`.
    """
    from bot.utils.pyro_compat import Button

    norm_style = _normalize_style(style)
    icon_id = int(icon) if icon is not None else None

    if copy_text is not None:
        return build_telethon_copy_button(
            str(text),
            str(copy_text),
            style=norm_style,
            icon=icon_id,
        )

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
    copy_text: str | None,
    *,
    style: str | None = "primary",
) -> list[list[Any]] | None:
    """Build a single-row inline keyboard with a copy button, or None if payload exceeds 256 chars."""
    btn = ui_button(text, copy_text=copy_text, style=style)
    return [[btn]] if btn is not None else None


def utf16_len(text: str | None) -> int:
    """Return exact UTF-16 code unit length (astral emojis count as 2 units)."""
    if not text:
        return 0
    return len(str(text).encode("utf-16-le")) // 2


def contains_telegram_html(text: str | None) -> bool:
    """Return True when `text` contains Telegram HTML formatting tags."""
    return bool(_TG_HTML_TAG_RE.search(str(text or "")))


def _is_html_parse_mode(parse_mode: Any | None) -> bool | None:
    if parse_mode is None:
        return None
    if isinstance(parse_mode, str):
        low = parse_mode.strip().lower()
    elif hasattr(parse_mode, "name"):
        low = str(parse_mode.name).strip().lower()
    else:
        return None
    if low == "html":
        return True
    if low in ("disabled", "none", "markdown", "md", "default"):
        return False
    return None


def clamp_html_utf16(text: str | None, max_utf16: int = 1024) -> str:
    """Clamp HTML text to ``max_utf16`` UTF-16 units without breaking tags, entities, or surrogates."""
    s = str(text or "")
    limit = max(0, int(max_utf16))
    if limit == 0:
        return ""
    if utf16_len(s) <= limit:
        return s
    if limit == 1:
        return "…"

    open_stack: list[str] = []
    running_utf16 = 0
    best_pos: int | None = None
    best_stack: list[str] = []
    stopped = False

    def _consume_plain(start: int, end: int) -> bool:
        nonlocal running_utf16, best_pos, best_stack
        closing_u16 = sum(len(t) + 3 for t in open_stack)
        for idx in range(start, end):
            ch_u16 = 2 if ord(s[idx]) > 0xFFFF else 1
            if running_utf16 + ch_u16 + 1 + closing_u16 > limit:
                return False
            running_utf16 += ch_u16
            best_pos = idx + 1
            best_stack = list(open_stack)
        return True

    pos = 0
    for m in _HTML_TOKEN_RE.finditer(s):
        if m.start() > pos and not _consume_plain(pos, m.start()):
            stopped = True
            break
        tok = m.group(0)
        tok_u16 = utf16_len(tok)
        if tok.startswith("&"):
            closing_u16 = sum(len(t) + 3 for t in open_stack)
            if running_utf16 + tok_u16 + 1 + closing_u16 > limit:
                stopped = True
                break
            running_utf16 += tok_u16
            best_pos = m.end()
            best_stack = list(open_stack)
        elif tok.startswith("</"):
            tag_name = tok[2:].split(None, 1)[0].rstrip("/>").lower()
            new_stack = list(open_stack)
            for k in range(len(new_stack) - 1, -1, -1):
                if new_stack[k] == tag_name:
                    del new_stack[k:]
                    break
            closing_u16 = sum(len(t) + 3 for t in new_stack)
            if running_utf16 + tok_u16 + 1 + closing_u16 > limit:
                stopped = True
                break
            open_stack = new_stack
            running_utf16 += tok_u16
            best_pos = m.end()
            best_stack = list(open_stack)
        else:
            tag_name = tok[1:].split(None, 1)[0].rstrip("/>").lower()
            if tok.endswith("/>") or tag_name in _VOID_HTML_TAGS:
                closing_u16 = sum(len(t) + 3 for t in open_stack)
                if running_utf16 + tok_u16 + 1 + closing_u16 > limit:
                    stopped = True
                    break
                running_utf16 += tok_u16
                best_pos = m.end()
                best_stack = list(open_stack)
            else:
                new_stack = open_stack + [tag_name]
                closing_u16 = sum(len(t) + 3 for t in new_stack)
                if running_utf16 + tok_u16 + 1 + closing_u16 > limit:
                    stopped = True
                    break
                open_stack = new_stack
                running_utf16 += tok_u16
        pos = m.end()

    if not stopped and pos < len(s):
        _consume_plain(pos, len(s))

    if best_pos is None:
        return "…"

    prefix = s[:best_pos].rstrip()
    closing = "".join(f"</{t}>" for t in reversed(best_stack))
    return f"{prefix}…{closing}"


def clamp_telegram_caption(
    text: str | None,
    max_utf16: int = 1024,
    *,
    parse_mode: Any | None = None,
) -> str | None:
    """Clamp a Telegram media caption to ``max_utf16`` UTF-16 code units."""
    if text is None:
        return None
    s = str(text)
    limit = max(0, int(max_utf16))
    if limit == 0:
        return ""
    if utf16_len(s) <= limit:
        return s
    if limit <= 1:
        return "…"[:limit]
    explicit_html = _is_html_parse_mode(parse_mode)
    if explicit_html is True:
        return clamp_html_utf16(s, limit)
    target = limit - 1  # reserve 1 UTF-16 unit for ellipsis
    lo, hi = 0, len(s)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if utf16_len(s[:mid]) <= target:
            lo = mid
        else:
            hi = mid - 1
    return s[:lo].rstrip() + "…"


def nsfw_delivery_caption(text: str | None, category: Any, *, parse_mode=None) -> str | None:
    """Mark a positively classified delivery with a caption-only label."""
    if str(category or "").strip().casefold() != "nsfw":
        return text
    label = "🔞 NSFW"
    caption = str(text or "")
    if caption == label or caption.startswith(label + "\n"):
        return clamp_telegram_caption(caption, 1024, parse_mode=parse_mode)
    return clamp_telegram_caption(label + ("\n" + caption if caption else ""), 1024, parse_mode=parse_mode)


def _fmt_size_compact(n_bytes: int) -> str:
    b = max(0, int(n_bytes or 0))
    if b >= 1024**3:
        return f"{b / (1024**3):.2f} GiB"
    if b >= 1024**2:
        return f"{b / (1024**2):.1f} MiB"
    if b >= 1024:
        return f"{b / 1024:.1f} KiB"
    return f"{b} B"


def _fmt_profile_video(prof: dict[str, Any] | None) -> str:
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


def _fmt_profile_tracks(prof: dict[str, Any] | None) -> str:
    if not isinstance(prof, dict) or not prof:
        return "?"
    a_list = prof.get("audio_tracks") or []
    s_list = prof.get("subtitle_tracks") or []
    a_langs = [str(a.get("language") or "und").lower() for a in a_list[:3]]
    a_desc = f"{len(a_list)}A" + (f"({','.join(a_langs)})" if a_langs else "")
    s_desc = f"{len(s_list)}S"
    return f"{a_desc} / {s_desc}"


def format_encode_diff(
    in_profile: dict[str, Any] | None,
    out_profile: dict[str, Any] | None,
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

    hdr = "<b>🔍 Encode Diff</b>"
    if filename:
        hdr += f"\n<code>{html_escape(filename[:110])}</code>"
    return f"{hdr}\n\n<pre><code>{html_escape(chr(10).join(lines))}</code></pre>"
