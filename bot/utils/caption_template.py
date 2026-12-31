"""Safe non-eval Rich Caption Template Engine (`/capfmt`) & Smart Filename Cleaner (`/cleanname`)."""

from __future__ import annotations

import html
import math
import os
import re
from typing import Any

from bot.utils.bot_utils import hbs, time_formatter
from bot.utils.ui_utils import (
    _TG_HTML_TAG_RE,
    clamp_telegram_caption,
    utf16_len,
)
from bot.utils.ui_utils import contains_telegram_html as template_uses_html

MAX_CAPTION_UTF16 = 1020

TOKEN_ALIASES = {
    "codec": "vcodec", "size": "out_size", "orig_size": "in_size",
    "audio_lang": "alang", "sub_lang": "slang",
}
SUPPORTED_TOKENS: tuple[str, ...] = (
    *TOKEN_ALIASES, "clean_title", "host",
    "category", "ssim", "psnr", "crf", "fps", "remux",
    "title",
    "clean_name",
    "season",
    "episode",
    "res",
    "vcodec",
    "bitdepth",
    "hdr",
    "acodec",
    "alang",
    "slang",
    "duration",
    "in_size",
    "out_size",
    "saved_pct",
    "enc_time",
    "preset",
    "crc32",
    "mediainfo_link",
    "part_tag",
    "track_badges",
    "chapters",
)
SUPPORTED_TOKEN_SET: frozenset[str] = frozenset(SUPPORTED_TOKENS)

DEFAULT_SAMPLE_TEMPLATE = (
    "🎬 {title}{?season} · S{season}{/season}{?episode} · Ep {episode}{/episode}{?part_tag} {part_tag}{/part_tag}\n"
    "🎞 {res} · {vcodec}{?bitdepth} {bitdepth}{/bitdepth}{?hdr} · {hdr}{/hdr}\n"
    "{?acodec}🔊 {acodec}{?alang} ({alang}){/alang}{/acodec}{?slang} | 💬 {slang}{/slang}\n"
    "{?in_size}📦 {in_size} → {out_size}{?saved_pct} (-{saved_pct}){/saved_pct}{/in_size}{?duration} · ⏱ {duration}{/duration}\n"
    "{?preset}🎛 Preset: {preset}{/preset}{?enc_time} · ⚡ {enc_time}{/enc_time}{?crc32} · [{crc32}]{/crc32}\n"
    "{?mediainfo_link}📋 MediaInfo: {mediainfo_link}{/mediainfo_link}"
)

SAMPLE_CAPTION_CONTEXT: dict[str, str] = {
    "category": "Anime", "ssim": "0.962", "psnr": "42.1", "crf": "28", "fps": "23.976", "remux": "Remux",
    "title": "Frieren Beyond Journey's End",
    "host": "media.example",
    "clean_name": "Frieren Beyond Journey's End S01E01 1080p HEVC.mkv",
    "season": "01",
    "episode": "01",
    "res": "1080p",
    "vcodec": "HEVC",
    "bitdepth": "10-bit",
    "hdr": "HDR10",
    "acodec": "Opus",
    "alang": "jpn, eng",
    "slang": "eng, ara",
    "duration": "24:12",
    "in_size": "1.42 GiB",
    "out_size": "386.5 MiB",
    "saved_pct": "73.4%",
    "enc_time": "2m 48s",
    "preset": "anime10",
    "crc32": "9A4F2C1E",
    "mediainfo_link": "https://telegra.ph/MediaInfo-Sample-01",
    "part_tag": "",
    "track_badges": "🔊 JP, EN | 💬 AR, EN",
    "chapters": "00:00 Opening\n01:30 Part A\n22:40 Ending",
}

TEMPLATE_PRESETS = {
    "filename_template": {
        "Compact": "{clean_title} [{res} {codec}]",
        "Detailed": "{title}{?episode} S{season}E{episode}{/episode} [{res} {codec}] ({size})",
    },
    "caption_template": {
        "Compact": "{title} · {res} · {codec}\n{orig_size} → {size} ({saved_pct})",
        "Detailed": DEFAULT_SAMPLE_TEMPLATE,
    },
}

_TAG_RE = re.compile(
    r"\{\?([a-zA-Z_][a-zA-Z0-9_]*)\}|\{/([a-zA-Z_][a-zA-Z0-9_]*)\}|\{([a-zA-Z_][a-zA-Z0-9_]*)\}"
)

_OMIT_SENTINEL = "\x00"


class TemplateSyntaxError(ValueError):
    """Raised when a caption template has unbalanced or malformed conditional blocks."""


def template_has_part_tag(template: str | None) -> bool:
    """Return True when `template` references `{part_tag}` or `{?part_tag}` (case-insensitive)."""
    return bool(re.search(r"\{\??part_tag\}", str(template or ""), re.IGNORECASE))


# ======================================================================
# UTF-16 Clamping (Telegram Caption Limit <= 1020 UTF-16 code units)
# ======================================================================


def clamp_caption_utf16(
    text: str | None,
    max_utf16: int = MAX_CAPTION_UTF16,
    *,
    html_mode: bool = False,
) -> str:
    """Cleanly clamp `text` to at most `max_utf16` UTF-16 code units without splitting surrogates."""
    res = clamp_telegram_caption(
        str(text or ""),
        max_utf16,
        parse_mode="html" if html_mode else "disabled",
    )
    return "" if res is None else res


# ======================================================================
# Safe Non-Eval Template Parser, Validator & Renderer
# ======================================================================


def _parse_template_ast(template: str, *, strict: bool = True) -> tuple[list[Any], list[str]]:
    """Parse template into a safe AST without `eval()` or `str.format()` attribute traversal.

    Returns `(ast_nodes, unknown_tokens)`.
    """
    src = str(template or "")
    stack: list[tuple[str | None, list[Any]]] = [(None, [])]
    unknown_tokens: list[str] = []
    pos = 0

    for m in _TAG_RE.finditer(src):
        if m.start() > pos:
            stack[-1][1].append(("lit", src[pos : m.start()]))
        pos = m.end()

        open_name, close_name, tok_name = m.group(1), m.group(2), m.group(3)
        if open_name is not None:
            key = open_name.lower()
            if key not in SUPPORTED_TOKEN_SET and key not in unknown_tokens:
                unknown_tokens.append(key)
            if len(stack) >= 32:
                raise TemplateSyntaxError("Templates support up to 31 nested blocks.")
            stack.append((key, []))
        elif close_name is not None:
            key = close_name.lower()
            if len(stack) == 1 or stack[-1][0] != key:
                if strict:
                    expected = stack[-1][0]
                    if expected:
                        raise TemplateSyntaxError(
                            f"Mismatched closing tag `{{/{close_name}}}`; expected `{{/{expected}}}`."
                        )
                    raise TemplateSyntaxError(f"Unexpected closing tag `{{/{close_name}}}` with no matching opener.")
                stack[-1][1].append(("lit", m.group(0)))
                continue
            cond_key, children = stack.pop()
            stack[-1][1].append(("cond", cond_key, children))
        elif tok_name is not None:
            key = tok_name.lower()
            if key in SUPPORTED_TOKEN_SET:
                stack[-1][1].append(("tok", key))
            else:
                if key not in unknown_tokens:
                    unknown_tokens.append(key)
                stack[-1][1].append(("lit", m.group(0)))

    if pos < len(src):
        stack[-1][1].append(("lit", src[pos:]))

    if len(stack) > 1:
        unclosed = [frame[0] for frame in stack[1:] if frame[0]]
        if strict:
            raise TemplateSyntaxError(f"Unclosed conditional block(s): {', '.join('{?' + u + '}' for u in unclosed)}.")
        while len(stack) > 1:
            cond_key, children = stack.pop()
            stack[-1][1].append(("cond", cond_key, children))

    return stack[0][1], unknown_tokens


def _validate_telegram_html(raw: str) -> str | None:
    """Validate balanced Telegram HTML tags and stray '<' characters when HTML mode applies."""
    if not template_uses_html(raw):
        return None
    cleaned = re.sub(r"\{[^{}]*\}", "", raw)
    stack: list[str] = []
    pos = 0
    for m in _TG_HTML_TAG_RE.finditer(cleaned):
        between = cleaned[pos : m.start()]
        if "<" in between:
            return "Unescaped '<' in HTML template (use &lt; for literal '<')."
        tok = m.group(0)
        if tok.startswith("</"):
            tag = tok[2:].split(None, 1)[0].rstrip("/>").lower()
            if not stack:
                return f"Unexpected closing HTML tag </{tag}> with no matching opening tag."
            if stack[-1] != tag:
                return f"Mismatched HTML tag </{tag}> (expected </{stack[-1]}>)."
            stack.pop()
        elif not tok.endswith("/>"):
            tag = tok[1:].split(None, 1)[0].rstrip("/>").lower()
            stack.append(tag)
        pos = m.end()
    if "<" in cleaned[pos:]:
        return "Unescaped '<' in HTML template (use &lt; for literal '<')."
    if stack:
        return f"Unclosed HTML tag(s): {', '.join(f'<{t}>' for t in reversed(stack))}."
    return None


def _validate_html_branch_balance(nodes: list[Any], open_stack: list[str] | None = None) -> str | None:
    """Validate that every conditional block is HTML-tag-balanced on its own when omitted or included."""
    for node in nodes:
        if node[0] != "cond":
            continue
        _cond_key, children = node[1], node[2]
        inner_lit = _flatten_nodes_for_html_check(children)
        if _TG_HTML_TAG_RE.search(inner_lit) or "<" in re.sub(r"\{[^{}]*\}", "", inner_lit):
            err = _validate_telegram_html(inner_lit)
            if err:
                return f"Conditional block '{{{{#{_cond_key}}}}}' must balance its own HTML tags: {err}"
        sub_err = _validate_html_branch_balance(children, open_stack)
        if sub_err:
            return sub_err
    return None


def _flatten_nodes_for_html_check(nodes: list[Any]) -> str:
    parts: list[str] = []
    for node in nodes:
        if node[0] == "lit":
            parts.append(node[1])
        elif node[0] == "cond":
            parts.append(_flatten_nodes_for_html_check(node[2]))
    return "".join(parts)


def validate_caption_template(template: str) -> tuple[bool, list[str], str | None]:
    """Validate caption template syntax, HTML tag balance, and token names.

    Returns `(is_valid, unknown_tokens, error_message_or_None)`.
    """
    raw = str(template or "").strip()
    if not raw:
        return False, [], "Template cannot be empty."
    if utf16_len(raw) > 2048:
        return False, [], "Template is too long (maximum 2048 UTF-16 units)."
    try:
        nodes, unknown = _parse_template_ast(raw, strict=True)
    except TemplateSyntaxError as exc:
        return False, [], str(exc)
    html_err = _validate_telegram_html(raw)
    if html_err:
        return False, unknown, html_err
    if template_uses_html(raw):
        branch_err = _validate_html_branch_balance(nodes)
        if branch_err:
            return False, unknown, branch_err
    return True, unknown, None


def _eval_nodes(nodes: list[Any], ctx: dict[str, str]) -> str:
    out: list[str] = []
    for node in nodes:
        kind = node[0]
        if kind == "lit":
            out.append(node[1])
        elif kind == "tok":
            val = ctx.get(node[1], "")
            out.append(val if val else _OMIT_SENTINEL)
        elif kind == "cond":
            cond_val = ctx.get(node[1], "")
            if cond_val:
                out.append(_eval_nodes(node[2], ctx))
            else:
                out.append(_OMIT_SENTINEL)
    return "".join(out)


_OMIT_FILLER_CHARS = frozenset(_OMIT_SENTINEL + "|·/-,: \t")


def _strip_empty_omission_brackets(s: str, open_ch: str, close_ch: str) -> str:
    """Linear-time replacement of brackets containing only omission sentinels and separators."""
    out: list[str] = []
    i = 0
    n = len(s)
    while i < n:
        if s[i] == open_ch:
            j = i + 1
            has_omit = False
            all_filler = True
            while j < n and s[j] != close_ch and s[j] != open_ch:
                ch = s[j]
                if ch == _OMIT_SENTINEL:
                    has_omit = True
                elif ch not in _OMIT_FILLER_CHARS:
                    all_filler = False
                    break
                j += 1
            if j < n and s[j] == close_ch and has_omit and all_filler:
                out.append(_OMIT_SENTINEL)
                i = j + 1
                continue
        out.append(s[i])
        i += 1
    return "".join(out)


def _cleanup_line_omissions(line: str) -> str | None:
    """Clean dangling separators/brackets left by omitted tokens or conditional blocks.

    Returns `None` when a line became completely empty due to omissions (so the line is dropped).
    """
    if _OMIT_SENTINEL not in line:
        return line.rstrip()

    s = line
    # Remove empty brackets/parens that only contained omitted tokens/separators (linear scan)
    s = _strip_empty_omission_brackets(s, "[", "]")
    s = _strip_empty_omission_brackets(s, "(", ")")

    # Collapse repeated separators around omissions (e.g. `1080p | \x00 | AAC` -> `1080p | AAC`)
    prev = None
    while prev != s:
        prev = s
        s = re.sub(r"([|·/])\s*\x00+\s*[|·/]", r"\1", s)
        s = re.sub(r"(\s+-\s+)\x00+\s*-\s+", r"\1", s)
        s = re.sub(r",\s*\x00+\s*,", ",", s)
        # Leading separator immediately after an omitted section at start of line
        s = re.sub(r"^\s*\x00+(?:\s*[|·/,\-–—:]+\s*)?", "", s)
        # Trailing separator immediately before an omitted section at end of line
        s = re.sub(r"(?:\s*[|·/,\-–—:]+\s*)?\x00+\s*$", "", s)
        # Adjacent separators immediately followed by omission before space/end
        s = re.sub(r"\s*[|·]\s*\x00+(?=\s|$)", "", s)
        s = re.sub(r"(?:^|\s)\x00+\s*[|·]\s*", " ", s)
        # Bracket/paren-anchored omissions: `[\x00 | HEVC]` -> `[HEVC]`, `[1080p | \x00]` -> `[1080p]`
        s = re.sub(r"([\[(])[ \t]*\x00+(?:[ \t]*[|·/,\-–—:]+[ \t]*|[ \t]+)?", r"\1", s)
        s = re.sub(r"(?:[ \t]*[|·/,\-–—:]+[ \t]*|[ \t]+)?\x00+[ \t]*([\]\)])", r"\1", s)

    # Strip remaining sentinels
    s = s.replace(_OMIT_SENTINEL, "")
    # Collapse horizontal spaces created by omissions while preserving leading indentation
    leading_ws = len(s) - len(s.lstrip(" \t"))
    body = re.sub(r"[ \t]{2,}", " ", s[leading_ws:]).strip()
    if not body or not re.search(r"[^\W_]", body):
        return None
    return s[:leading_ws] + body


def render_caption_template(
    template: str,
    context: dict[str, Any] | None = None,
    *,
    max_utf16: int = MAX_CAPTION_UTF16,
    html_mode: bool | None = None,
) -> str:
    """Safely render a caption template with conditional blocks, separator cleanup, and UTF-16 clamping."""
    raw_tmpl = str(template or "")
    if not raw_tmpl.strip():
        return ""

    is_html = template_uses_html(raw_tmpl) if html_mode is None else bool(html_mode)
    norm_ctx: dict[str, str] = {}
    if isinstance(context, dict):
        for key in SUPPORTED_TOKENS:
            val = context.get(key, context.get(TOKEN_ALIASES.get(key, "")))
            if key == "clean_title" and val is None:
                val = os.path.splitext(str(context.get("clean_name") or context.get("title") or ""))[0]
            if val is None:
                norm_ctx[key] = ""
            else:
                sval = str(val).replace("\x00", "").strip()
                norm_ctx[key] = html.escape(sval, quote=True) if (is_html and sval) else sval

    try:
        nodes, _ = _parse_template_ast(raw_tmpl[:2048], strict=False)
    except TemplateSyntaxError:
        return ""
    evaluated = _eval_nodes(nodes, norm_ctx)

    cleaned_lines: list[str] = []
    for line in evaluated.split("\n"):
        cleaned = _cleanup_line_omissions(line)
        if cleaned is not None:
            cleaned_lines.append(cleaned)

    joined = "\n".join(cleaned_lines)
    # Collapse 3+ consecutive newlines down to 2 and trim leading/trailing blank lines
    joined = re.sub(r"\n{3,}", "\n\n", joined).strip("\n").strip()
    return clamp_caption_utf16(joined, max_utf16=max_utf16, html_mode=is_html)


# ======================================================================
# Smart Filename Cleaner (`/cleanname`)
# ======================================================================

_MEDIA_EXTS = frozenset({
    ".mkv", ".mp4", ".m4v", ".webm", ".mov", ".avi", ".ts", ".m2ts",
    ".flv", ".wmv", ".mpg", ".mpeg", ".3gp", ".ogm", ".ogv", ".srt", ".ass", ".ssa",
})

# Unambiguous web TLDs safe for bare (no `www.`/`http://`) domain stripping.
# Excludes English/media words like hd, tv, live, movies, watch, stream, me, us, to, in, pro, top, fun, co.
_STRICT_WEB_TLDS = (
    r"com|net|org|xyz|biz|cc|ws|su|ru|pw|gg|io"
)

# Bracketed or parenthesized URLs/domains/handles anywhere
_BRACKET_DOMAIN_RE = re.compile(
    rf"[\[\(]\s*(?:(?:https?://|www\.)[a-z0-9][a-z0-9\-]*(?:\.[a-z0-9\-]+)+(?:/[^\s\]\)]*)?|"
    rf"[a-z0-9][a-z0-9\-]*(?:\.[a-z0-9\-]+)*\.(?:{_STRICT_WEB_TLDS})(?:/[^\s\]\)]*)?)\s*[\]\)]",
    re.IGNORECASE,
)
_BRACKET_HANDLE_RE = re.compile(r"[\[\(]\s*(?:join\s+)?@[a-zA-Z0-9_]{3,}\s*[\]\)]", re.IGNORECASE)
_BRACKET_PROMO_RE = re.compile(
    r"[\[\(]\s*(?:free\s+at|download(?:ed)?\s+(?:from|at)|watch\s+(?:at|on)|join(?:\s+us)?\s+(?:on|at)?|visit)\s+[^\]\)]+[\]\)]",
    re.IGNORECASE,
)

# Leading junk prefixes
_LEAD_URL_RE = re.compile(
    r"^(?:https?://)(?:www\.)?[a-z0-9][a-z0-9\-]*(?:\.[a-z0-9\-]+)+(?:/\S*)?\s*(?:[-–—_|·•:]+\s*)*",
    re.IGNORECASE,
)
_LEAD_WWW_RE = re.compile(
    r"^www\.[a-z0-9][a-z0-9\-]*(?:\.[a-z0-9\-]+)+(?:/\S*)?\s*(?:[-–—_|·•:]+\s*)*",
    re.IGNORECASE,
)
_LEAD_DOMAIN_RE = re.compile(
    rf"^[a-z0-9][a-z0-9\-]*(?:\.[a-z0-9\-]+)*\.(?:{_STRICT_WEB_TLDS})(?![a-z0-9])\s*[-–—_|·•:]+\s*",
    re.IGNORECASE,
)
_LEAD_PROMO_RE = re.compile(
    r"^(?:free\s+at|download(?:ed)?\s+(?:from|at)|watch\s+(?:at|on)|join(?:\s+us)?\s+(?:on|at)?|"
    r"visit|shared\s+by|uploaded\s+by|mirror(?:ed)?\s+by|powered\s+by)\s+[^-–—|\n]+?\s*[-–—_|·•:]+\s*",
    re.IGNORECASE,
)
_LEAD_HANDLE_RE = re.compile(
    r"^(?:join\s+)?@[a-zA-Z0-9_]{3,}\s*(?:[-–—_|·•:]+\s*)+",
    re.IGNORECASE,
)

# Trailing junk suffixes
_TRAIL_HANDLE_RE = re.compile(r"\s*[-–—_|·•]+\s*@[a-zA-Z0-9_]{3,}\s*$", re.IGNORECASE)
_TRAIL_DOMAIN_RE = re.compile(
    rf"\s*[-–—_|·•]+\s*(?:(?:https?://|www\.)[a-z0-9][a-z0-9\-]*(?:\.[a-z0-9\-]+)+(?:/\S*)?|"
    rf"[a-z0-9][a-z0-9\-]*(?:\.[a-z0-9\-]+)*\.(?:{_STRICT_WEB_TLDS})(?:/\S*)?)\s*$",
    re.IGNORECASE,
)

_CODEC_FAMILY_PATTERNS: dict[str, re.Pattern[str]] = {
    "h264": re.compile(r"(?<![A-Za-z0-9])(?:x264|h\.?\s*264|avc1?)(?![A-Za-z0-9])", re.IGNORECASE),
    "hevc": re.compile(r"(?<![A-Za-z0-9])(?:x265|h\.?\s*265|hevc)(?![A-Za-z0-9])", re.IGNORECASE),
    "av1": re.compile(r"(?<![A-Za-z0-9])(?:av1|svtav1)(?![A-Za-z0-9])", re.IGNORECASE),
    "vp9": re.compile(r"(?<![A-Za-z0-9])(?:vp9)(?![A-Za-z0-9])", re.IGNORECASE),
    "legacy": re.compile(r"(?<![A-Za-z0-9])(?:xvid|divx|mpeg4)(?![A-Za-z0-9])", re.IGNORECASE),
}

# Keep the decimal in explicitly tagged episodes, not a dotted year or 1080p suffix.
_EPISODE_DECIMAL_RE = re.compile(
    r"(?<![^\s._(\[-])((?:s\d+[ ._-]*)?e(?:p(?:isode)?)?[ ._-]*)(\d+\.\d{1,3})(?=$|[ ._\[\]()-])",
    re.IGNORECASE,
)
_PROTECTED_DOT_RE = re.compile(r"(?<!\d)(?:[1-9]\.[01])(?!\d)|(?<![A-Za-z0-9])(?:v\d+\.\d+)(?!\d)", re.IGNORECASE)


def _codec_family(vcodec: str | None) -> str | None:
    low = str(vcodec or "").strip().lower()
    if not low or low == "copy":
        return None
    if any(k in low for k in ("265", "hevc")):
        return "hevc"
    if any(k in low for k in ("264", "avc")):
        return "h264"
    if "av1" in low:
        return "av1"
    if "vp9" in low:
        return "vp9"
    return None


def _strip_dots_preserving_decimals(stem: str) -> str:
    """Replace dot-separated release delimiters with spaces while keeping `5.1`, `2.0`, `v1.2`, etc."""
    s = re.sub(r"\.{2,}", " ", stem)
    placeholders: list[tuple[str, str]] = []

    def _hold(value: str) -> str:
        tok = f"\x01DOT{len(placeholders)}\x02"
        placeholders.append((tok, value))
        return tok

    protected = _EPISODE_DECIMAL_RE.sub(lambda m: m[1] + _hold(m[2]), s)
    protected = _PROTECTED_DOT_RE.sub(lambda m: _hold(m[0]), protected)
    dot_count = protected.count(".")
    if dot_count >= 2 or (dot_count == 1 and " " not in protected):
        protected = protected.replace(".", " ")
    elif dot_count == 1:
        protected = re.sub(r"(?<=[A-Za-z0-9]{2})\.(?=[A-Za-z0-9]{2})", " ", protected)
    for tok, orig in placeholders:
        protected = protected.replace(tok, orig)
    return protected


def clean_filename(
    filename: str,
    *,
    target_vcodec: str | None = None,
    keep_ext: bool = True,
) -> str:
    """Clean messy Telegram/release filenames of junk prefixes, mismatched codecs, and noisy delimiters."""
    raw = str(filename or "").replace("\x00", "").strip()
    if not raw:
        return ""

    # Strip any directory prefix safely
    raw = raw.replace("\\", "/").rsplit("/", 1)[-1].strip()
    stem, ext = os.path.splitext(raw)
    if ext.lower() not in _MEDIA_EXTS:
        stem, ext = raw, ""
    orig_stem = stem

    # 1. Remove bracketed/parenthesized domains, handles, and promo tags
    s = _BRACKET_DOMAIN_RE.sub(" ", stem)
    s = _BRACKET_HANDLE_RE.sub(" ", s)
    s = _BRACKET_PROMO_RE.sub(" ", s)

    # 2. Iteratively strip stacked leading/trailing junk prefixes & suffixes
    for _ in range(6):
        before = s
        s = s.lstrip(" \t-–—_|·•:")
        s = _LEAD_URL_RE.sub("", s)
        s = _LEAD_WWW_RE.sub("", s)
        s = _LEAD_DOMAIN_RE.sub("", s)
        s = _LEAD_PROMO_RE.sub("", s)
        s = _LEAD_HANDLE_RE.sub("", s)
        s = _TRAIL_HANDLE_RE.sub("", s)
        s = _TRAIL_DOMAIN_RE.sub("", s)
        s = s.strip()
        if s == before:
            break

    # 3. Strip redundant mismatched video codec tags when target codec is known
    target_fam = _codec_family(target_vcodec)
    if target_fam is not None:
        for fam, pat in _CODEC_FAMILY_PATTERNS.items():
            if fam == target_fam:
                continue
            s = pat.sub(" ", s)

    # 4. Normalize underscores and excessive dots
    s = re.sub(r"_+", " ", s)
    s = _strip_dots_preserving_decimals(s)

    # 5. Remove empty brackets/parens and collapse separators & whitespace
    for _ in range(3):
        s = re.sub(r"\[\s*(?:[-–—|·/,\s]*)\]", " ", s)
        s = re.sub(r"\(\s*(?:[-–—|·/,\s]*)\)", " ", s)
        s = re.sub(r"\[\s+", "[", s)
        s = re.sub(r"\s+\]", "]", s)
        s = re.sub(r"\(\s+", "(", s)
        s = re.sub(r"\s+\)", ")", s)
        s = re.sub(r"\s+[-–—]\s+(?:[-–—]\s+)+", " - ", s)
        s = re.sub(r"\s{2,}", " ", s)

    s = s.strip(" \t-–—_|·•.")
    if not s:
        s = re.sub(r"\s{2,}", " ", orig_stem.replace("_", " ")).strip() or "video"

    from bot.utils.ani_utils import _extract_multipart_token, _preserve_multipart_token

    cleaned = f"{s}{ext}" if (keep_ext and ext) else s
    return _preserve_multipart_token(cleaned, _extract_multipart_token(raw))


# ======================================================================
# Context Builder for Live Pipeline & `/capfmt test`
# ======================================================================


def _normalize_res_label(width: int, height: int) -> str:
    w = max(0, int(width or 0))
    h = max(0, int(height or 0))
    # Apply the same size tiers to portrait video and its landscape equivalent.
    if 0 < w < h:
        w, h = h, w
    if h >= 2000 or w >= 3800:
        return "2160p"
    if h >= 1350 or w >= 2500:
        return "1440p"
    if h >= 1000 or w >= 1900:
        return "1080p"
    if h >= 680 or w >= 1260:
        return "720p"
    if h >= 440 or w >= 820:
        return "480p"
    if h > 0:
        return f"{h}p"
    return ""


def _normalize_vcodec_label(vcodec: str | None) -> str:
    low = str(vcodec or "").strip().lower()
    if not low:
        return ""
    if any(k in low for k in ("265", "hevc")):
        return "HEVC"
    if any(k in low for k in ("264", "avc")):
        return "H.264"
    if "av1" in low:
        return "AV1"
    if "vp9" in low:
        return "VP9"
    return low.upper()


def _normalize_acodec_label(acodec: str | None) -> str:
    low = str(acodec or "").strip().lower()
    if not low:
        return ""
    mapping = {
        "opus": "Opus",
        "libopus": "Opus",
        "aac": "AAC",
        "ac3": "AC3",
        "eac3": "EAC3",
        "flac": "FLAC",
        "dts": "DTS",
        "mp3": "MP3",
        "vorbis": "Vorbis",
        "truehd": "TrueHD",
    }
    return mapping.get(low, low.upper())


def _caption_positive_int(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    try:
        n = int(value)
        return n if n > 0 and math.isfinite(n) else 0
    except (TypeError, ValueError, OverflowError):
        return 0


def _caption_positive_seconds(value: Any) -> float:
    if isinstance(value, bool):
        return 0.0
    try:
        n = float(value)
        return n if math.isfinite(n) and n > 0 else 0.0
    except (TypeError, ValueError, OverflowError):
        return 0.0


def _format_media_duration(seconds: float) -> str:
    secs = round(_caption_positive_seconds(seconds))
    if secs <= 0:
        return ""
    hrs, rem = divmod(secs, 3600)
    mins, s = divmod(rem, 60)
    if hrs > 0:
        return f"{hrs}:{mins:02d}:{s:02d}"
    return f"{mins:02d}:{s:02d}"


def _raw_track_language(track: dict[str, Any]) -> Any:
    language = track.get("language")
    if not language and isinstance(track.get("tags"), dict):
        language = track["tags"].get("language")
    return language


def _format_track_langs(tracks: Any) -> str:
    if not isinstance(tracks, list) or not tracks:
        return ""
    seen: list[str] = []
    non_und: list[str] = []
    for t in tracks:
        if not isinstance(t, dict):
            continue
        lang = str(_raw_track_language(t) or "und").strip().lower() or "und"
        if lang not in seen:
            seen.append(lang)
        if lang != "und" and lang not in non_und:
            non_und.append(lang)
    chosen = non_und if non_und else seen
    return ", ".join(chosen[:5])


_TRACK_BADGE_SHORT: dict[str, str] = {
    "jpn": "JP",
    "eng": "EN",
    "ara": "AR",
    "spa": "ES",
    "fre": "FR",
    "fra": "FR",
    "ger": "DE",
    "deu": "DE",
    "ita": "IT",
    "por": "PT",
    "rus": "RU",
    "kor": "KO",
    "chi": "ZH",
    "zho": "ZH",
    "hin": "HI",
    "ind": "ID",
    "tur": "TR",
    "vie": "VI",
    "tha": "TH",
    "pol": "PL",
    "dut": "NL",
    "nld": "NL",
}


def format_track_badges(media_profile: dict[str, Any] | None) -> str:
    """Format compact emoji track language badges (e.g. `🔊 JP, EN | 💬 AR, EN`) from a media profile."""
    if not isinstance(media_profile, dict):
        return ""
    from bot.utils.track_utils import normalize_lang_code

    def _collect_badges(tracks: Any) -> list[str]:
        if not isinstance(tracks, list) or not tracks:
            return []
        badges: list[str] = []
        for t in tracks:
            if not isinstance(t, dict):
                continue
            norm = normalize_lang_code(_raw_track_language(t))
            if not norm or norm in ("und", "none"):
                continue
            lbl = _TRACK_BADGE_SHORT.get(norm, norm.upper())
            if lbl not in badges:
                badges.append(lbl)
            if len(badges) >= 5:
                break
        return badges

    audio_tracks = media_profile.get("audio_tracks")
    if audio_tracks is None:
        audio_tracks = media_profile.get("audio_streams")
    sub_tracks = media_profile.get("subtitle_tracks")
    if sub_tracks is None:
        sub_tracks = media_profile.get("subtitle_streams")

    a_badges = _collect_badges(audio_tracks)
    s_badges = _collect_badges(sub_tracks)
    parts: list[str] = []
    if a_badges:
        parts.append(f"🔊 {', '.join(a_badges)}")
    if s_badges:
        parts.append(f"💬 {', '.join(s_badges)}")
    return " | ".join(parts)


def build_caption_context(
    *,
    filename: str = "",
    output_filename: str = "",
    title: str | None = None,
    season: Any | None = None,
    episode: Any | None = None,
    out_profile: dict[str, Any] | None = None,
    src_profile: dict[str, Any] | None = None,
    input_bytes: int = 0,
    output_bytes: int = 0,
    encode_seconds: float = 0.0,
    preset: str = "",
    crc32_val: str = "",
    mediainfo_link: str = "",
    part_tag: str = "",
    target_vcodec: str | None = None,
    decisions=None,
    remuxed=False,
    chapters: list[dict[str, Any]] | None = None,
    host: str = "",
) -> dict[str, str]:
    """Build a complete context dictionary from media probe profiles and job stats."""
    source = src_profile if isinstance(src_profile, dict) else {}
    prof = out_profile if isinstance(out_profile, dict) and out_profile else source

    raw_vcodec = prof.get("vcodec") or target_vcodec or ""
    vcodec_lbl = _normalize_vcodec_label(raw_vcodec)

    ref_name = output_filename or filename or ""
    cleaned = clean_filename(ref_name, target_vcodec=raw_vcodec or target_vcodec)

    parsed_title = str(title or "").strip()
    parsed_season = str(season).strip() if season not in (None, "") else ""
    parsed_episode = str(episode).strip() if episode not in (None, "") else ""

    if not parsed_title or not parsed_season or not parsed_episode:
        try:
            import anitopy

            p = anitopy.parse(clean_filename(filename or output_filename or "", target_vcodec=raw_vcodec))
            if isinstance(p, dict):
                if not parsed_title:
                    parsed_title = str(p.get("anime_title") or "").strip()
                if not parsed_season:
                    sn = p.get("anime_season")
                    if isinstance(sn, list) and sn:
                        sn = sn[0]
                    if sn:
                        parsed_season = str(sn).strip()
                if not parsed_episode:
                    ep = p.get("episode_number")
                    if isinstance(ep, list) and ep:
                        ep = ep[0]
                    if ep:
                        parsed_episode = str(ep).strip()
        except Exception:
            pass

    if not parsed_title:
        parsed_title = os.path.splitext(cleaned or ref_name)[0].strip()

    width = _caption_positive_int(prof.get("width"))
    height = _caption_positive_int(prof.get("height"))
    res_lbl = _normalize_res_label(width, height)

    bits = _caption_positive_int(prof.get("bit_depth"))
    bitdepth_lbl = f"{bits}-bit" if bits > 0 else ""

    trc = str(prof.get("color_transfer") or "").strip().lower()
    if trc in ("smpte2084", "pq"):
        hdr_lbl = "HDR10"
    elif trc in ("arib-std-b67", "hlg"):
        hdr_lbl = "HLG"
    else:
        hdr_lbl = ""

    audio_tracks = prof.get("audio_tracks") or prof.get("audio_streams") or []
    sub_tracks = prof.get("subtitle_tracks") or prof.get("subtitle_streams") or []
    first_acodec = (
        (audio_tracks[0].get("codec_name") or audio_tracks[0].get("codec"))
        if (audio_tracks and isinstance(audio_tracks[0], dict))
        else ""
    )
    acodec_lbl = _normalize_acodec_label(first_acodec)
    alang_lbl = _format_track_langs(audio_tracks)
    slang_lbl = _format_track_langs(sub_tracks)
    track_badges_lbl = format_track_badges(prof)

    dur_val = _caption_positive_seconds(prof.get("duration")) or _caption_positive_seconds(source.get("duration"))
    dur_lbl = _format_media_duration(dur_val)

    in_b = _caption_positive_int(input_bytes) or _caption_positive_int(source.get("size_bytes"))
    out_b = _caption_positive_int(output_bytes) or _caption_positive_int(prof.get("size_bytes"))
    in_sz_lbl = hbs(in_b) if in_b > 0 else ""
    out_sz_lbl = hbs(out_b) if out_b > 0 else ""

    saved_lbl = ""
    if in_b > 0 and out_b > 0 and out_b < in_b:
        pct = ((in_b - out_b) / in_b) * 100.0
        if pct >= 0.05:
            saved_lbl = f"{pct:.1f}%"

    enc_s = _caption_positive_seconds(encode_seconds)
    enc_time_lbl = time_formatter(enc_s) if enc_s > 0 else ""

    from bot.utils.frame_selection import format_chapters_token

    raw_chapters = (
        chapters
        if chapters is not None
        else (prof.get("chapters") or source.get("chapters"))
    )
    chapters_lbl = format_chapters_token(raw_chapters, max_items=8)

    return {
        "title": parsed_title,
        "clean_name": cleaned,
        "clean_title": clean_filename(parsed_title),
        "host": host,
        "season": parsed_season,
        "episode": parsed_episode,
        "res": res_lbl,
        "vcodec": vcodec_lbl,
        "bitdepth": bitdepth_lbl,
        "hdr": hdr_lbl,
        "acodec": acodec_lbl,
        "alang": alang_lbl,
        "slang": slang_lbl,
        "duration": dur_lbl,
        "in_size": in_sz_lbl,
        "out_size": out_sz_lbl,
        "saved_pct": saved_lbl,
        "enc_time": enc_time_lbl,
        "preset": str(preset or "").strip(),
        "crc32": str(crc32_val or "").strip().upper(),
        "mediainfo_link": str(mediainfo_link or "").strip(),
        "part_tag": str(part_tag or "").strip(),
        "track_badges": track_badges_lbl,
        "chapters": chapters_lbl,
        **{key: str((decisions or {}).get(key)) if (decisions or {}).get(key) is not None else ""
           for key in ("category", "ssim", "psnr", "crf")},
        "fps": str(prof.get("fps") or (decisions or {}).get("fps") or source.get("fps") or ""),
        "remux": "Remux" if remuxed else "",
    }


def validate_media_template(key, value):
    """Validate a new template while allowing an empty value to restore defaults."""
    if not isinstance(value, str) or key not in TEMPLATE_PRESETS:
        raise ValueError("Expected a media template")
    value = value.strip()
    if not value:
        return ""
    valid, unknown, error = validate_caption_template(value)
    if not valid or unknown:
        raise ValueError(error or "Unknown tokens: " + ", ".join(unknown))
    if key == "filename_template" and template_uses_html(value):
        raise ValueError("Filename templates use plain text.")
    return value


def render_filename_template(template, context, fallback):
    """Build one portable path component and preserve the actual container suffix."""
    _, suffix = os.path.splitext(fallback)
    rendered = render_caption_template(template, context, html_mode=False)
    stem = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f]+', " ", rendered)
    stem = re.sub(r"\s+", " ", stem).strip(" .")
    if not stem:
        return fallback
    if suffix and stem.lower().endswith(suffix.lower()):
        stem = stem[:-len(suffix)].rstrip(" .")
    if re.fullmatch(r"(?i:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|COM[1-9¹²³]|LPT[1-9¹²³])",
                    stem.partition(".")[0].rstrip()):
        stem = "_" + stem
    stem = stem.encode("utf-8")[:220 - len(suffix.encode("utf-8"))].decode("utf-8", "ignore").rstrip(" .")
    return stem + suffix if stem else fallback


def preview_media_template(key, value):
    value = validate_media_template(key, value)
    if not value:
        return "Uses the standard format."
    context = {**SAMPLE_CAPTION_CONTEXT, "part_tag": ""}
    if key == "filename_template":
        return render_filename_template(value, context, "example.mkv")
    return render_caption_template(value, context)
