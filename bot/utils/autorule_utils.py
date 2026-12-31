"""Declarative Auto-Rule Router (`/autorule`) with ordered persistence, validation, and 2-stage evaluation."""

from __future__ import annotations

import functools
import json
import math
import os
import re
import threading
import time
from collections.abc import Iterable
from typing import Any

from bot import LOGS
from bot.utils.audio_utils import parse_norm_flag
from bot.utils.bot_utils import atomic_write_text, hbs
from bot.utils.preset_utils import normalize_preset_name
from bot.utils.intel_settings import JOB_PRESENTATION_KEYS, validate
from bot.utils.sub_utils import _canon_lang
from bot.utils.target_size import parse_target_size_spec
from bot.utils.ui_utils import html_escape
from bot.utils.video_filters import VALID_HDR_MODES, is_hdr_profile

AUTORULES_FILE = ".autorules.json"
_autorules_lock = threading.RLock()


@functools.lru_cache(maxsize=256)
def _compile_autorule_regex(pattern: str) -> re.Pattern[str]:
    """Compile and cache ReDoS-safe case-insensitive autorule regex patterns."""
    from bot.utils.queue_query import compile_safe_regex

    return compile_safe_regex(pattern, re.IGNORECASE, max_len=256)

VALID_OPS = (">=", "<=", "==", ">", "<")

_PRIORITY_TO_CANON: dict[str, str] = {
    "high": "high",
    "hi": "high",
    "h": "high",
    "2": "high",
    "normal": "normal",
    "norm": "normal",
    "med": "normal",
    "n": "normal",
    "1": "normal",
    "low": "low",
    "lo": "low",
    "l": "low",
    "0": "low",
}

PRIORITY_CANON_TO_INT: dict[str, int] = {
    "high": 2,
    "normal": 1,
    "low": 0,
}

_SIZE_UNITS: dict[str, int] = {
    "": 1,
    "b": 1,
    "k": 1024,
    "kb": 1024,
    "kib": 1024,
    "m": 1024**2,
    "mb": 1024**2,
    "mib": 1024**2,
    "g": 1024**3,
    "gb": 1024**3,
    "gib": 1024**3,
    "t": 1024**4,
    "tb": 1024**4,
    "tib": 1024**4,
}

_SIZE_SPEC_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*([a-zA-Z]*)$")
_DUR_PART_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(h|hr|hrs|hour|hours|m|min|mins|minute|minutes|s|sec|secs|second|seconds)", re.IGNORECASE)
_SIZE_MATCHER_RE = re.compile(r"^size\s*(>=|<=|==|=|>|<)\s*(.+)$", re.IGNORECASE)
_HEIGHT_MATCHER_RE = re.compile(r"^height\s*(>=|<=|==|=|>|<)\s*(\d+)\s*p?$", re.IGNORECASE)
_DUR_MATCHER_RE = re.compile(r"^(?:dur|duration)\s*(>=|<=|==|=|>|<)\s*(.+)$", re.IGNORECASE)
_KBPS_MATCHER_RE = re.compile(r"^(?:kbps|bitrate)\s*(>=|<=|==|=|>|<)\s*(\d+(?:\.\d+)?)\s*(?:kbps|k)?$", re.IGNORECASE)
_FPS_MATCHER_RE = re.compile(r"^fps\s*(>=|<=|==|=|>|<)\s*(\d+(?:\.\d+)?)\s*(?:fps)?$", re.IGNORECASE)
_CHANNELS_MATCHER_RE = re.compile(r"^(?:channels|ch)\s*(>=|<=|==|=|>|<)\s*(\d+)$", re.IGNORECASE)
_CODEC_TOKEN_RE = re.compile(r"^[a-z0-9_+-]{1,24}$")
_LANG_TOKEN_RE = re.compile(r"^[a-z]{2,12}$")

_CODEC_ALIASES: dict[str, str] = {
    "h265": "hevc",
    "x265": "hevc",
    "hev1": "hevc",
    "hvc1": "hevc",
    "hevc": "hevc",
    "h264": "h264",
    "x264": "h264",
    "avc": "h264",
    "avc1": "h264",
    "av01": "av1",
    "libsvtav1": "av1",
    "svtav1": "av1",
    "libaom-av1": "av1",
    "av1": "av1",
    "vp09": "vp9",
    "libvpx-vp9": "vp9",
    "vp9": "vp9",
    "libopus": "opus",
    "opus": "opus",
    "mp4a": "aac",
    "libfdk_aac": "aac",
    "aac": "aac",
    "libmp3lame": "mp3",
    "mp3": "mp3",
    "libvorbis": "vorbis",
    "vorbis": "vorbis",
}


def _norm_codec_token(raw: Any) -> str:
    low = str(raw or "").strip().lower()
    if not low:
        return ""
    return _CODEC_ALIASES.get(low, low)


def _norm_lang_token(raw: Any) -> str:
    return _canon_lang(str(raw or "").strip())


def _fmt_clean_num(val: float) -> str:
    if abs(val - round(val)) < 1e-9:
        return str(int(round(val)))
    return f"{val:.3f}".rstrip("0").rstrip(".")


def parse_size_bytes(spec: Any) -> int:
    """Parse human size like `2.5G`, `500M`, `1024K`, `100B`, `1T` into positive integer bytes."""
    raw = str(spec or "").strip()
    if not raw:
        raise ValueError("Size value cannot be empty.")
    m = _SIZE_SPEC_RE.match(raw)
    if not m:
        raise ValueError(f"Invalid size specification: {raw!r} (expected e.g. 500M, 2.5G, 1T).")
    num = float(m.group(1))
    unit = (m.group(2) or "").lower()
    if unit not in _SIZE_UNITS:
        raise ValueError(f"Unknown size unit {unit!r} in {raw!r} (use B, K, M, G, or T).")
    total = int(round(num * _SIZE_UNITS[unit]))
    if total <= 0:
        raise ValueError(f"Size must be greater than zero: {raw!r}.")
    return total


def parse_duration_seconds(spec: Any) -> float:
    """Parse duration like `60m`, `10m`, `1.5h`, `90s`, or `1h30m` into positive seconds."""
    raw = str(spec or "").strip()
    if not raw:
        raise ValueError("Duration value cannot be empty.")
    # Bare number -> seconds
    if re.fullmatch(r"\d+(?:\.\d+)?", raw):
        sec = float(raw)
        if sec <= 0:
            raise ValueError(f"Duration must be greater than zero: {raw!r}.")
        return sec
    pos = 0
    total = 0.0
    for m in _DUR_PART_RE.finditer(raw):
        if raw[pos : m.start()].strip():
            raise ValueError(f"Invalid duration specification: {raw!r} (use s, m, or h, e.g. 60m, 1h30m).")
        val = float(m.group(1))
        u = m.group(2).lower()
        if u.startswith("h"):
            total += val * 3600.0
        elif u.startswith("m"):
            total += val * 60.0
        else:
            total += val
        pos = m.end()
    if pos == 0 or raw[pos:].strip():
        raise ValueError(f"Invalid duration specification: {raw!r} (use s, m, or h, e.g. 60m, 10s, 1.5h).")
    if total <= 0:
        raise ValueError(f"Duration must be greater than zero: {raw!r}.")
    return round(total, 3)


def _split_arrow(spec: str) -> tuple[str, str]:
    """Split `<matchers> -> <actions>` on the last unquoted arrow (`->`, `=>`, or `→`)."""
    s = str(spec or "").strip()
    if not s:
        raise ValueError("Rule cannot be empty. Format: `<matchers> -> <actions>`.")
    in_quote: str | None = None
    last_arrow: tuple[int, int] | None = None
    i = 0
    n = len(s)
    while i < n:
        ch = s[i]
        if in_quote:
            if ch == "\\" and i + 1 < n and s[i + 1] == in_quote:
                i += 2
                continue
            if ch == in_quote:
                in_quote = None
            i += 1
            continue
        if ch in ('"', "'"):
            in_quote = ch
            i += 1
            continue
        if s.startswith("->", i) or s.startswith("=>", i):
            last_arrow = (i, i + 2)
            i += 2
            continue
        if ch == "→":
            last_arrow = (i, i + 1)
            i += 1
            continue
        i += 1

    if in_quote:
        raise ValueError("Unclosed quote in autorule specification.")
    if last_arrow is None:
        raise ValueError("Missing `->` separator. Format: `<matchers> -> <actions>`.")
    left = s[: last_arrow[0]].strip()
    right = s[last_arrow[1] :].strip()
    return left, right


def _split_rule_tokens(segment: str) -> list[str]:
    """Quote-aware tokenizer that preserves regex backslashes like `\\d`, `\\s`, `\\b`."""
    tokens: list[str] = []
    cur: list[str] = []
    in_quote: str | None = None
    i = 0
    n = len(segment)
    while i < n:
        ch = segment[i]
        if in_quote:
            if ch == "\\" and i + 1 < n and segment[i + 1] == in_quote:
                cur.append(in_quote)
                i += 2
                continue
            if ch == in_quote:
                in_quote = None
                i += 1
                continue
            cur.append(ch)
            i += 1
            continue
        if ch in ('"', "'"):
            in_quote = ch
            i += 1
            continue
        if ch.isspace():
            if cur:
                tokens.append("".join(cur))
                cur = []
            i += 1
            continue
        cur.append(ch)
        i += 1

    if in_quote:
        raise ValueError("Unclosed quote in autorule specification.")
    if cur:
        tokens.append("".join(cur))
    return tokens


def _parse_bool_action(raw: str, key: str) -> bool:
    low = str(raw or "").strip().lower()
    if low in ("on", "true", "yes", "1"):
        return True
    if low in ("off", "false", "no", "0"):
        return False
    raise ValueError(f"Invalid value {raw!r} for `{key}`. Use `on` or `off`.")


def _norm_op(op: str) -> str:
    return "==" if op == "=" else op


def parse_autorule_spec(spec: str) -> dict[str, Any]:
    """Parse and strictly validate `<matchers> -> <actions>` into a canonical rule dict."""
    if (
        re.fullmatch(r"category[=:][\w,]+\s+\w+=.+", spec or "", re.IGNORECASE)
        and "->" not in spec
    ):
        spec = " -> ".join(spec.split(maxsplit=1))
    left, right = _split_arrow(spec)
    if not left:
        raise ValueError("At least one matcher (or `*` for all) is required before `->`.")
    if not right:
        raise ValueError("At least one action is required after `->`.")

    m_tokens = _split_rule_tokens(left)
    a_tokens = _split_rule_tokens(right)
    if not m_tokens:
        raise ValueError("At least one matcher (or `*` for all) is required before `->`.")
    if not a_tokens:
        raise ValueError("At least one action is required after `->`.")

    matchers: dict[str, Any] = {}
    for tok in m_tokens:
        low = tok.lower()
        if low in ("*", "any"):
            continue
        if low.startswith(("category:", "category=")):
            categories = low[9:].split(",")
            if not all(re.fullmatch("[a-z][a-z0-9_]{0,31}", x) for x in categories):
                raise ValueError("Invalid category matcher")
            matchers["category"] = list(dict.fromkeys(categories))
            continue
        if low.startswith("chat:") or low.startswith("chat="):
            raw_ids = tok[5:].strip()
            if not raw_ids:
                raise ValueError("`chat:` matcher requires a numeric chat ID.")
            chat_ids = matchers.setdefault("chat", [])
            for part in raw_ids.split(","):
                p = part.strip()
                if not p:
                    continue
                try:
                    cid = int(p)
                except ValueError as exc:
                    raise ValueError(f"Invalid chat ID {p!r} in `{tok}`.") from exc
                if cid not in chat_ids:
                    chat_ids.append(cid)
            if not chat_ids:
                raise ValueError("`chat:` matcher requires a numeric chat ID.")
            continue

        if low.startswith(("re:", "re=", "regex:", "regex=")):
            sep_idx = 2 if low.startswith(("re:", "re=")) else 5
            pattern = tok[sep_idx + 1 :]
            if not pattern:
                raise ValueError("`re:` matcher requires a non-empty regular expression.")
            if len(pattern) > 256:
                raise ValueError("Regex pattern exceeds 256 characters.")
            try:
                _compile_autorule_regex(pattern)
            except re.error as exc:
                raise ValueError(f"Invalid regex {pattern!r}: {exc}") from exc
            matchers.setdefault("re", []).append(pattern)
            continue

        m_sz = _SIZE_MATCHER_RE.match(tok)
        if m_sz:
            op = _norm_op(m_sz.group(1))
            raw_sz = m_sz.group(2).strip()
            sz_bytes = parse_size_bytes(raw_sz)
            matchers.setdefault("size", []).append({"op": op, "bytes": sz_bytes, "raw": raw_sz})
            continue

        m_h = _HEIGHT_MATCHER_RE.match(tok)
        if m_h:
            op = _norm_op(m_h.group(1))
            h_val = int(m_h.group(2))
            if h_val <= 0:
                raise ValueError(f"Height must be positive in `{tok}`.")
            matchers.setdefault("height", []).append({"op": op, "value": h_val, "raw": str(h_val)})
            continue

        m_d = _DUR_MATCHER_RE.match(tok)
        if m_d:
            op = _norm_op(m_d.group(1))
            raw_dur = m_d.group(2).strip()
            dur_s = parse_duration_seconds(raw_dur)
            matchers.setdefault("dur", []).append({"op": op, "seconds": dur_s, "raw": raw_dur})
            continue

        m_k = _KBPS_MATCHER_RE.match(tok)
        if m_k:
            op = _norm_op(m_k.group(1))
            raw_k = m_k.group(2).strip()
            k_val = float(raw_k)
            if not math.isfinite(k_val) or k_val <= 0:
                raise ValueError(f"Bitrate kbps must be positive in `{tok}`.")
            matchers.setdefault("kbps", []).append({"op": op, "value": k_val, "raw": _fmt_clean_num(k_val)})
            continue

        m_fps = _FPS_MATCHER_RE.match(tok)
        if m_fps:
            op = _norm_op(m_fps.group(1))
            raw_f = m_fps.group(2).strip()
            f_val = float(raw_f)
            if not math.isfinite(f_val) or f_val <= 0:
                raise ValueError(f"FPS must be positive in `{tok}`.")
            matchers.setdefault("fps", []).append({"op": op, "value": f_val, "raw": _fmt_clean_num(f_val)})
            continue

        m_ch = _CHANNELS_MATCHER_RE.match(tok)
        if m_ch:
            op = _norm_op(m_ch.group(1))
            c_val = int(m_ch.group(2))
            if c_val < 0 or c_val > 64:
                raise ValueError(f"Channels out of range in `{tok}`.")
            matchers.setdefault("channels", []).append({"op": op, "value": c_val, "raw": str(c_val)})
            continue

        if low.startswith(("vcodec:", "vcodec=", "acodec:", "acodec=")):
            key_nm = "vcodec" if low.startswith("v") else "acodec"
            raw_list = tok[7:].strip()
            if not raw_list:
                raise ValueError(f"`{key_nm}:` matcher requires at least one codec.")
            vals = matchers.setdefault(key_nm, [])
            for part in raw_list.split(","):
                c = _norm_codec_token(part)
                if not c or not _CODEC_TOKEN_RE.fullmatch(c):
                    raise ValueError(f"Invalid codec {part!r} in `{tok}`.")
                if c not in vals:
                    vals.append(c)
            if not vals:
                raise ValueError(f"`{key_nm}:` matcher requires at least one codec.")
            continue

        if low.startswith(("hdr:", "hdr=")):
            raw_hdr = tok[4:].strip()
            matchers["hdr"] = _parse_bool_action(raw_hdr, "hdr")
            continue

        if low.startswith(("alang:", "alang=", "slang:", "slang=")):
            key_nm = "alang" if low.startswith("a") else "slang"
            raw_list = tok[6:].strip()
            if not raw_list:
                raise ValueError(f"`{key_nm}:` matcher requires at least one language code.")
            vals = matchers.setdefault(key_nm, [])
            for part in raw_list.split(","):
                lg = _norm_lang_token(part)
                if not lg or not _LANG_TOKEN_RE.fullmatch(lg):
                    raise ValueError(f"Invalid language code {part!r} in `{tok}`.")
                if lg not in vals:
                    vals.append(lg)
            if not vals:
                raise ValueError(f"`{key_nm}:` matcher requires at least one language code.")
            continue

        raise ValueError(
            f"Unknown or malformed matcher {tok!r}. Supported: chat:<id>, re:<regex>, "
            "size>2.5G, height>=1080, dur>60m, vcodec:hevc, acodec:opus, kbps>4500, "
            "hdr:true, fps>50, channels>2, alang:jpn, slang:ara (or `*`)."
        )

    actions: dict[str, Any] = {}
    for tok in a_tokens:
        if "=" not in tok:
            raise ValueError(f"Action {tok!r} must use `key=value` format.")
        raw_k, raw_v = tok.split("=", 1)
        k = raw_k.strip().lower()
        v = raw_v.strip()
        if not v:
            raise ValueError(f"Action `{k}` requires a value.")

        if k in ("preset", "pre"):
            actions["preset"] = normalize_preset_name(v)
        elif k == "target":
            parse_target_size_spec(v)  # strict validation
            actions["target"] = "tg2g" if v.lower() in ("tg2g", "tg", "telegram", "2g_tg") else v
        elif k in JOB_PRESENTATION_KEYS:
            actions[k] = validate(k, "" if k == "caption_template" and v == "off" else v)
        elif k in ("spoiler", "has_spoiler"):
            actions["spoiler"] = _parse_bool_action(v, "spoiler")
        elif k in ("pri", "priority"):
            v_low = v.lower()
            if v_low not in _PRIORITY_TO_CANON:
                raise ValueError(f"Invalid priority {v!r}. Use `high`, `normal`, or `low`.")
            actions["pri"] = _PRIORITY_TO_CANON[v_low]
        elif k in ("autocrop", "crop"):
            actions["autocrop"] = _parse_bool_action(v, "autocrop")
        elif k in ("tonemap", "hdr"):
            v_low = v.lower()
            if v_low not in VALID_HDR_MODES:
                raise ValueError(
                    f"Invalid tonemap mode {v!r}. Choose one of: {', '.join(VALID_HDR_MODES)}."
                )
            actions["tonemap"] = v_low
        elif k == "norm":
            v_low = v.lower()
            if v_low in ("0", "false", "off", "no", "none"):
                actions["norm"] = False
            elif v_low in ("1", "true", "on", "auto", "yes"):
                actions["norm"] = True
            else:
                parsed_n = parse_norm_flag(v)
                if parsed_n is None:
                    actions["norm"] = False
                elif parsed_n.get("target_i") is not None:
                    actions["norm"] = _fmt_clean_num(float(parsed_n["target_i"]))
                else:
                    actions["norm"] = v_low
        elif k == "hardsub":
            v_low = v.lower()
            if v_low in ("false", "off", "no", "none"):
                actions["hardsub"] = False
            elif len(v) > 32 or any(ch.isspace() for ch in v):
                raise ValueError(f"Invalid hardsub selector {v!r}.")
            else:
                actions["hardsub"] = v_low if v.isalpha() else v
        elif k in ("wm", "watermark"):
            actions["wm"] = _parse_bool_action(v, "wm")
        elif k in ("fchannel", "fwd"):
            v_low = v.lower()
            if v_low in ("0", "false", "off", "no", "none"):
                actions["fchannel"] = 0
            else:
                try:
                    actions["fchannel"] = int(v)
                except ValueError as exc:
                    raise ValueError(f"Invalid fchannel chat ID {v!r}.") from exc
        elif k == "skip":
            v_low = v.lower()
            if v_low not in ("compact", "copy"):
                raise ValueError(f"Invalid skip mode {v!r}. Use `compact` or `copy`.")
            actions["skip"] = v_low
        else:
            raise ValueError(
                f"Unknown action {k!r}. Supported: preset, target, spoiler, pri, autocrop, "
                "tonemap, norm, hardsub, wm, fchannel, skip."
            )

    if not actions:
        raise ValueError("At least one valid action is required after `->`.")

    rule: dict[str, Any] = {
        "matchers": matchers,
        "actions": actions,
        "created_at": round(time.time(), 3),
    }
    rule["raw"] = format_rule_summary(rule)
    return rule


def format_rule_summary(rule: dict[str, Any]) -> str:
    """Format a rule dict back into canonical `<matchers> -> <actions>` text."""
    matchers = rule.get("matchers") if isinstance(rule.get("matchers"), dict) else {}
    actions = rule.get("actions") if isinstance(rule.get("actions"), dict) else {}

    m_parts: list[str] = []
    chats = matchers.get("chat") or []
    if chats:
        m_parts.append("chat:" + ",".join(str(c) for c in chats))
    for pat in matchers.get("re") or []:
        if any(ch.isspace() for ch in str(pat)):
            escaped = str(pat).replace('"', '\\"')
            m_parts.append(f're:"{escaped}"')
        else:
            m_parts.append(f"re:{pat}")
    for cond in matchers.get("size") or []:
        raw_lbl = cond.get("raw") or hbs(int(cond.get("bytes", 0)))
        m_parts.append(f"size{cond['op']}{raw_lbl}")
    for cond in matchers.get("height") or []:
        m_parts.append(f"height{cond['op']}{cond['value']}")
    for cond in matchers.get("dur") or []:
        raw_lbl = cond.get("raw") or f"{int(cond.get('seconds', 0))}s"
        m_parts.append(f"dur{cond['op']}{raw_lbl}")
    for key_nm in ("category", "vcodec", "acodec", "alang", "slang"):
        vals = matchers.get(key_nm) or []
        if vals:
            m_parts.append(f"{key_nm}:" + ",".join(str(v) for v in vals))
    for cond in matchers.get("kbps") or []:
        raw_lbl = cond.get("raw") or _fmt_clean_num(float(cond.get("value", 0)))
        m_parts.append(f"kbps{cond['op']}{raw_lbl}")
    if "hdr" in matchers and isinstance(matchers.get("hdr"), bool):
        m_parts.append(f"hdr:{'true' if matchers['hdr'] else 'false'}")
    for cond in matchers.get("fps") or []:
        raw_lbl = cond.get("raw") or _fmt_clean_num(float(cond.get("value", 0)))
        m_parts.append(f"fps{cond['op']}{raw_lbl}")
    for cond in matchers.get("channels") or []:
        m_parts.append(f"channels{cond['op']}{cond['value']}")

    if not m_parts:
        m_parts.append("*")

    a_parts: list[str] = []
    for k in (
        "preset",
        "target",
        "spoiler",
        *JOB_PRESENTATION_KEYS,
        "pri",
        "autocrop",
        "tonemap",
        "norm",
        "hardsub",
        "wm",
        "fchannel",
        "skip",
    ):
        if k not in actions:
            continue
        v = actions[k]
        if isinstance(v, bool):
            a_parts.append(f"{k}={'on' if v else 'off'}")
        elif k == "caption_template":
            a_parts.append(f"{k}={json.dumps(v, ensure_ascii=False) if v else 'off'}")
        elif k == "fchannel" and int(v) == 0:
            a_parts.append("fchannel=off")
        else:
            a_parts.append(f"{k}={v}")

    return f"{' '.join(m_parts)} -> {' '.join(a_parts)}"


_PROBE_MATCHER_KEYS = (
    "category",
    "height",
    "dur",
    "vcodec",
    "acodec",
    "kbps",
    "hdr",
    "fps",
    "channels",
    "alang",
    "slang",
)


def rule_has_probe_matchers(rule: dict[str, Any]) -> bool:
    """Return True if rule depends on post-probe ffprobe fields."""
    matchers = rule.get("matchers") if isinstance(rule.get("matchers"), dict) else {}
    return any(
        (matchers.get(k) is not None and matchers.get(k) != [])
        for k in _PROBE_MATCHER_KEYS
    )


_VALID_MATCHER_KEYS = frozenset({"chat", "re", "size", *_PROBE_MATCHER_KEYS})
_VALID_ACTION_KEYS = frozenset(
    {
        "preset",
        "target",
        "spoiler",
        *JOB_PRESENTATION_KEYS,
        "pri",
        "autocrop",
        "tonemap",
        "norm",
        "hardsub",
        "wm",
        "fchannel",
        "skip",
    }
)


def _normalize_loaded_rule(entry: Any) -> dict[str, Any] | None:
    if isinstance(entry, str):
        try:
            rule = parse_autorule_spec(entry)
            rule["created_at"] = 0.0
            return rule
        except ValueError:
            return None
    if not isinstance(entry, dict):
        return None
    if "matchers" in entry and "actions" in entry:
        try:
            raw_m = entry.get("matchers")
            raw_a = entry.get("actions")
            if not isinstance(raw_m, dict) or not isinstance(raw_a, dict) or not raw_a:
                return None
            if any(k not in _VALID_MATCHER_KEYS for k in raw_m):
                return None

            norm_m: dict[str, Any] = {}
            if "category" in raw_m:
                cats = raw_m["category"]
                if (
                    not isinstance(cats, list)
                    or not cats
                    or not all(
                        isinstance(x, str) and re.fullmatch("[a-z][a-z0-9_]{0,31}", x)
                        for x in cats
                    )
                ):
                    return None
                norm_m["category"] = cats
            if "chat" in raw_m and raw_m["chat"] is not None:
                if not isinstance(raw_m["chat"], list):
                    return None
                chats: list[int] = []
                for cid in raw_m["chat"]:
                    if isinstance(cid, bool) or not isinstance(cid, int):
                        return None
                    if cid not in chats:
                        chats.append(cid)
                if chats:
                    norm_m["chat"] = chats

            if "re" in raw_m and raw_m["re"] is not None:
                if not isinstance(raw_m["re"], list):
                    return None
                pats: list[str] = []
                for pat in raw_m["re"]:
                    if not isinstance(pat, str) or not pat or len(pat) > 256:
                        return None
                    _compile_autorule_regex(pat)
                    pats.append(pat)
                if pats:
                    norm_m["re"] = pats

            if "size" in raw_m and raw_m["size"] is not None:
                if not isinstance(raw_m["size"], list):
                    return None
                s_conds: list[dict[str, Any]] = []
                for c in raw_m["size"]:
                    if not isinstance(c, dict):
                        return None
                    op = _norm_op(str(c.get("op") or ""))
                    bval = c.get("bytes")
                    if (
                        op not in VALID_OPS
                        or isinstance(bval, bool)
                        or not isinstance(bval, (int, float))
                        or not math.isfinite(bval)
                        or bval <= 0
                    ):
                        return None
                    s_conds.append({"op": op, "bytes": int(bval), "raw": str(c.get("raw") or hbs(int(bval)))})
                if s_conds:
                    norm_m["size"] = s_conds

            if "height" in raw_m and raw_m["height"] is not None:
                if not isinstance(raw_m["height"], list):
                    return None
                h_conds: list[dict[str, Any]] = []
                for c in raw_m["height"]:
                    if not isinstance(c, dict):
                        return None
                    op = _norm_op(str(c.get("op") or ""))
                    hval = c.get("value")
                    if op not in VALID_OPS or isinstance(hval, bool) or not isinstance(hval, int) or hval <= 0:
                        return None
                    h_conds.append({"op": op, "value": hval, "raw": str(c.get("raw") or hval)})
                if h_conds:
                    norm_m["height"] = h_conds

            if "dur" in raw_m and raw_m["dur"] is not None:
                if not isinstance(raw_m["dur"], list):
                    return None
                d_conds: list[dict[str, Any]] = []
                for c in raw_m["dur"]:
                    if not isinstance(c, dict):
                        return None
                    op = _norm_op(str(c.get("op") or ""))
                    sval = c.get("seconds")
                    if (
                        op not in VALID_OPS
                        or isinstance(sval, bool)
                        or not isinstance(sval, (int, float))
                        or not math.isfinite(sval)
                        or sval <= 0
                    ):
                        return None
                    d_conds.append({"op": op, "seconds": float(sval), "raw": str(c.get("raw") or f"{int(sval)}s")})
                if d_conds:
                    norm_m["dur"] = d_conds

            for c_key in ("vcodec", "acodec"):
                if c_key in raw_m and raw_m[c_key] is not None:
                    if not isinstance(raw_m[c_key], list):
                        return None
                    clist: list[str] = []
                    for cv in raw_m[c_key]:
                        cn = _norm_codec_token(cv)
                        if not cn or not _CODEC_TOKEN_RE.fullmatch(cn):
                            return None
                        if cn not in clist:
                            clist.append(cn)
                    if clist:
                        norm_m[c_key] = clist

            for f_key in ("kbps", "fps"):
                if f_key in raw_m and raw_m[f_key] is not None:
                    if not isinstance(raw_m[f_key], list):
                        return None
                    f_conds: list[dict[str, Any]] = []
                    for c in raw_m[f_key]:
                        if not isinstance(c, dict):
                            return None
                        op = _norm_op(str(c.get("op") or ""))
                        fval = c.get("value")
                        if (
                            op not in VALID_OPS
                            or isinstance(fval, bool)
                            or not isinstance(fval, (int, float))
                            or not math.isfinite(fval)
                            or fval <= 0
                        ):
                            return None
                        f_conds.append(
                            {"op": op, "value": float(fval), "raw": str(c.get("raw") or _fmt_clean_num(float(fval)))}
                        )
                    if f_conds:
                        norm_m[f_key] = f_conds

            if "hdr" in raw_m and raw_m["hdr"] is not None:
                if not isinstance(raw_m["hdr"], bool):
                    return None
                norm_m["hdr"] = raw_m["hdr"]

            if "channels" in raw_m and raw_m["channels"] is not None:
                if not isinstance(raw_m["channels"], list):
                    return None
                c_conds: list[dict[str, Any]] = []
                for c in raw_m["channels"]:
                    if not isinstance(c, dict):
                        return None
                    op = _norm_op(str(c.get("op") or ""))
                    cval = c.get("value")
                    if op not in VALID_OPS or isinstance(cval, bool) or not isinstance(cval, int) or cval < 0 or cval > 64:
                        return None
                    c_conds.append({"op": op, "value": cval, "raw": str(c.get("raw") if c.get("raw") is not None else cval)})
                if c_conds:
                    norm_m["channels"] = c_conds

            for l_key in ("alang", "slang"):
                if l_key in raw_m and raw_m[l_key] is not None:
                    if not isinstance(raw_m[l_key], list):
                        return None
                    llist: list[str] = []
                    for lv in raw_m[l_key]:
                        ln = _norm_lang_token(lv)
                        if not ln or not _LANG_TOKEN_RE.fullmatch(ln):
                            return None
                        if ln not in llist:
                            llist.append(ln)
                    if llist:
                        norm_m[l_key] = llist

            norm_a: dict[str, Any] = {}
            for ak, av in raw_a.items():
                if ak not in _VALID_ACTION_KEYS:
                    return None
                if ak == "preset":
                    norm_a["preset"] = normalize_preset_name(av)
                elif ak == "target":
                    av_s = str(av or "").strip()
                    parse_target_size_spec(av_s)
                    norm_a["target"] = "tg2g" if av_s.lower() in ("tg2g", "tg", "telegram", "2g_tg") else av_s
                elif ak in JOB_PRESENTATION_KEYS:
                    norm_a[ak] = validate(ak, av)
                elif ak in ("spoiler", "autocrop", "wm"):
                    if not isinstance(av, bool):
                        return None
                    norm_a[ak] = av
                elif ak == "pri":
                    p_low = str(av or "").strip().lower()
                    if p_low not in _PRIORITY_TO_CANON:
                        return None
                    norm_a["pri"] = _PRIORITY_TO_CANON[p_low]
                elif ak == "tonemap":
                    t_low = str(av or "").strip().lower()
                    if t_low not in VALID_HDR_MODES:
                        return None
                    norm_a["tonemap"] = t_low
                elif ak == "norm":
                    if isinstance(av, bool):
                        norm_a["norm"] = av
                    else:
                        n_s = str(av or "").strip().lower()
                        parsed_n = parse_norm_flag(n_s)
                        if parsed_n is None:
                            norm_a["norm"] = False
                        elif parsed_n.get("target_i") is not None:
                            norm_a["norm"] = _fmt_clean_num(float(parsed_n["target_i"]))
                        else:
                            norm_a["norm"] = n_s
                elif ak == "hardsub":
                    if av is False:
                        norm_a["hardsub"] = False
                    elif isinstance(av, bool):
                        return None
                    else:
                        h_s = str(av or "").strip()
                        if not h_s or len(h_s) > 32 or any(ch.isspace() for ch in h_s):
                            return None
                        norm_a["hardsub"] = h_s.lower() if h_s.isalpha() else h_s
                elif ak == "fchannel":
                    if isinstance(av, bool):
                        return None
                    norm_a["fchannel"] = int(av)
                elif ak == "skip":
                    sk_low = str(av or "").strip().lower()
                    if sk_low not in ("compact", "copy"):
                        return None
                    norm_a["skip"] = sk_low

            if not norm_a:
                return None

            cleaned = {
                "matchers": norm_m,
                "actions": norm_a,
                "created_at": float(entry.get("created_at") or 0.0),
            }
            cleaned["raw"] = format_rule_summary(cleaned)
            return cleaned
        except Exception:
            return None
    raw = entry.get("raw")
    if isinstance(raw, str) and raw.strip():
        try:
            rule = parse_autorule_spec(raw)
            # Legacy raw-only rules must not acquire a new revision on every read.
            try:
                created = float(entry.get("created_at") or 0.0)
            except (TypeError, ValueError, OverflowError):
                created = 0.0
            rule["created_at"] = created if math.isfinite(created) else 0.0
            return rule
        except ValueError:
            return None
    return None


def load_autorules(path: str | None = None) -> list[dict[str, Any]]:
    """Load ordered autorules from disk (`.autorules.json`)."""
    store_path = AUTORULES_FILE if path is None else path
    if not store_path or not os.path.isfile(store_path):
        return []
    with _autorules_lock:
        try:
            with open(store_path, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
        except Exception as exc:
            LOGS.warning(f"[autorule] Failed to read {store_path}: {exc}")
            return []

    if isinstance(raw, dict):
        items = raw.get("rules") if isinstance(raw.get("rules"), list) else []
    elif isinstance(raw, list):
        items = raw
    else:
        return []

    rules: list[dict[str, Any]] = []
    for item in items:
        norm = _normalize_loaded_rule(item)
        if norm is not None:
            rules.append(norm)
    return rules


def save_autorules(
    rules: list[dict[str, Any]],
    path: str | None = None,
    *,
    mirror: bool = True,
) -> list[dict[str, Any]]:
    """Atomically save ordered autorules to disk and optionally mirror to MongoDB (`filterdb['autorules']`)."""
    store_path = AUTORULES_FILE if path is None else path
    cleaned: list[dict[str, Any]] = []
    for item in rules or []:
        norm = _normalize_loaded_rule(item)
        if norm is not None:
            cleaned.append(norm)

    payload = {"version": 1, "rules": cleaned}
    serialized = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    with _autorules_lock:
        atomic_write_text(store_path, serialized)
    if mirror and (path is None or store_path == AUTORULES_FILE):
        try:
            from bot.utils.db_utils import schedule_mongo_mirror

            schedule_mongo_mirror(serialized.rstrip("\n"), "autorules")
        except Exception:
            pass
    return cleaned


def add_autorule(spec: str, *, path: str | None = None) -> tuple[int, dict[str, Any]]:
    """Parse, validate, append a new ordered rule, persist, and return `(1_based_idx, rule)`."""
    rule = parse_autorule_spec(spec)
    with _autorules_lock:
        rules = load_autorules(path=path)
        rules.append(rule)
        saved = save_autorules(rules, path=path)
    return len(saved), saved[-1]


class AutoruleRevisionConflict(Exception):
    """The ordered rule snapshot changed before a positional mutation."""


def delete_autorule(
    index_1based: int, *, path: str | None = None, expected_revision: str | None = None
) -> dict[str, Any]:
    """Delete from the expected ordered snapshot, or use the legacy index-only API."""
    idx = int(index_1based)
    with _autorules_lock:
        rules = load_autorules(path=path)
        if expected_revision is not None and autorule_revision(rules) != expected_revision:
            raise AutoruleRevisionConflict("Autorules changed. Refresh and confirm the deletion again.")
        if idx < 1 or idx > len(rules):
            raise IndexError(f"Rule index {idx} out of range (1..{len(rules)}).")
        removed = rules.pop(idx - 1)
        save_autorules(rules, path=path)
    return removed


def clear_autorules(*, path: str | None = None) -> int:
    """Remove all autorules and persist. Returns count of removed rules."""
    with _autorules_lock:
        rules = load_autorules(path=path)
        count = len(rules)
        save_autorules([], path=path)
    return count


def _compare_num(actual: float, op: str, target: float) -> bool:
    if op == ">":
        return actual > target
    if op == ">=":
        return actual >= target
    if op == "<":
        return actual < target
    if op == "<=":
        return actual <= target
    if op == "==":
        return abs(actual - target) < 1e-9
    return False


def _matches_enqueue_conditions(matchers: dict[str, Any], ctx: dict[str, Any]) -> bool:
    """Evaluate `chat`, `re`, and `size` matchers (all AND-combined)."""
    chats = matchers.get("chat") or []
    if chats:
        ctx_chats: set[int] = set()
        for key in ("chat_id", "forward_from_chat_id"):
            val = ctx.get(key)
            if val is not None:
                try:
                    ctx_chats.add(int(val))
                except (TypeError, ValueError):
                    pass
        if not any(int(c) in ctx_chats for c in chats):
            return False

    regexes = matchers.get("re") or []
    if regexes:
        fname = str(ctx.get("filename") or "")
        if not fname:
            return False
        for pat in regexes:
            try:
                if not _compile_autorule_regex(str(pat)).search(fname):
                    return False
            except (re.error, ValueError):
                return False

    size_conds = matchers.get("size") or []
    if size_conds:
        raw_sz = ctx.get("size_bytes")
        try:
            sz = int(raw_sz) if raw_sz is not None else 0
        except (TypeError, ValueError):
            sz = 0
        if sz <= 0:
            return False
        for cond in size_conds:
            if not _compare_num(float(sz), str(cond["op"]), float(cond["bytes"])):
                return False

    return True


def extract_profile_autorule_fields(profile: dict[str, Any] | None) -> dict[str, Any]:
    """Extract normalized post-probe matcher context fields from a cached `MediaProfile` dict."""
    if not isinstance(profile, dict):
        return {}
    audio_streams = profile.get("audio_streams") or profile.get("audio_tracks") or []
    sub_streams = profile.get("subtitle_streams") or profile.get("subtitle_tracks") or []

    vcodec = _norm_codec_token(profile.get("vcodec") or "")
    if not vcodec:
        v_streams = profile.get("video_streams") or []
        if isinstance(v_streams, list) and v_streams and isinstance(v_streams[0], dict):
            vcodec = _norm_codec_token(v_streams[0].get("codec_name") or v_streams[0].get("codec") or "")

    acodecs: list[str] = []
    channels_list: list[int] = []
    alangs: list[str] = []
    for ast in audio_streams:
        if not isinstance(ast, dict):
            continue
        cn = _norm_codec_token(ast.get("codec") or ast.get("codec_name") or "")
        if cn and cn not in acodecs:
            acodecs.append(cn)
        ch = ast.get("channels")
        if ch is not None and not isinstance(ch, bool):
            try:
                channels_list.append(int(ch))
            except (TypeError, ValueError):
                pass
        a_tags = ast.get("tags") if isinstance(ast.get("tags"), dict) else {}
        raw_alang = ast.get("language") or a_tags.get("language") or a_tags.get("LANGUAGE")
        lg = _norm_lang_token(raw_alang)
        if lg and lg not in alangs:
            alangs.append(lg)

    slangs: list[str] = []
    for sst in sub_streams:
        if not isinstance(sst, dict):
            continue
        s_tags = sst.get("tags") if isinstance(sst.get("tags"), dict) else {}
        raw_slang = sst.get("language") or s_tags.get("language") or s_tags.get("LANGUAGE")
        lg = _norm_lang_token(raw_slang)
        if lg and lg not in slangs:
            slangs.append(lg)

    raw_bps = profile.get("bitrate_bps") or profile.get("vbitrate_bps") or 0
    try:
        kbps = round(float(raw_bps) / 1000.0, 3) if float(raw_bps) > 0 else 0.0
    except (TypeError, ValueError):
        kbps = 0.0

    try:
        fps_val = float(profile.get("fps") or 0.0)
    except (TypeError, ValueError):
        fps_val = 0.0

    fields: dict[str, Any] = {
        "probed": True,
        "vcodec": vcodec,
        "acodecs": acodecs,
        "kbps": kbps,
        "hdr": bool(is_hdr_profile(profile)),
        "fps": fps_val,
        "channels_list": channels_list,
        "alangs": alangs,
        "slangs": slangs,
    }
    if int(profile.get("height") or 0) > 0:
        fields["height"] = int(profile["height"])
    if float(profile.get("duration") or 0.0) > 0:
        fields["duration"] = float(profile["duration"])
    if int(profile.get("size_bytes") or 0) > 0:
        fields["size_bytes"] = int(profile["size_bytes"])
    return fields


def _matches_probe_conditions(matchers: dict[str, Any], ctx: dict[str, Any]) -> tuple[bool, list[str]]:
    """Evaluate post-probe matchers against `ctx`.

    Returns `(matched, missing_fields)` where `missing_fields` lists probe keys
    needed by the rule that are absent from `ctx`.
    """
    missing: list[str] = []
    probed = bool(ctx.get("probed"))

    if matchers.get("category"):
        if not ctx.get("category"):
            missing.append("category")
        elif ctx["category"] not in matchers["category"]:
            return False, []
    h_conds = matchers.get("height") or []
    if h_conds:
        raw_h = ctx.get("height")
        try:
            h = int(raw_h) if (raw_h is not None and not isinstance(raw_h, bool)) else 0
        except (TypeError, ValueError):
            h = 0
        if h <= 0:
            missing.append("height")
        else:
            for cond in h_conds:
                if not _compare_num(float(h), str(cond["op"]), float(cond["value"])):
                    return False, []

    d_conds = matchers.get("dur") or []
    if d_conds:
        raw_d = ctx.get("duration")
        try:
            dur = float(raw_d) if (raw_d is not None and not isinstance(raw_d, bool)) else 0.0
        except (TypeError, ValueError):
            dur = 0.0
        if dur <= 0.0:
            missing.append("dur")
        else:
            for cond in d_conds:
                if not _compare_num(dur, str(cond["op"]), float(cond["seconds"])):
                    return False, []

    vc_wanted = matchers.get("vcodec") or []
    if vc_wanted:
        raw_vc = _norm_codec_token(ctx.get("vcodec") or "")
        if not raw_vc:
            if not probed:
                missing.append("vcodec")
            else:
                return False, []
        elif raw_vc not in vc_wanted:
            return False, []

    ac_wanted = matchers.get("acodec") or []
    if ac_wanted:
        raw_acs = ctx.get("acodecs")
        if raw_acs is None and ctx.get("acodec"):
            raw_acs = [ctx.get("acodec")]
        if raw_acs is None:
            if not probed:
                missing.append("acodec")
            else:
                return False, []
        else:
            norm_acs = {_norm_codec_token(c) for c in raw_acs if c}
            if not any(c in norm_acs for c in ac_wanted):
                return False, []

    k_conds = matchers.get("kbps") or []
    if k_conds:
        raw_kbps = ctx.get("kbps")
        if raw_kbps is None and ctx.get("bitrate_bps"):
            try:
                raw_kbps = float(ctx["bitrate_bps"]) / 1000.0
            except (TypeError, ValueError):
                raw_kbps = None
        try:
            kbps = float(raw_kbps) if (raw_kbps is not None and not isinstance(raw_kbps, bool)) else 0.0
        except (TypeError, ValueError):
            kbps = 0.0
        if kbps <= 0.0:
            missing.append("kbps")
        else:
            for cond in k_conds:
                if not _compare_num(kbps, str(cond["op"]), float(cond["value"])):
                    return False, []

    if "hdr" in matchers and isinstance(matchers.get("hdr"), bool):
        raw_hdr = ctx.get("hdr")
        if raw_hdr is None or not isinstance(raw_hdr, bool):
            missing.append("hdr")
        elif bool(raw_hdr) is not matchers["hdr"]:
            return False, []

    fps_conds = matchers.get("fps") or []
    if fps_conds:
        raw_fps = ctx.get("fps")
        try:
            fps = float(raw_fps) if (raw_fps is not None and not isinstance(raw_fps, bool)) else 0.0
        except (TypeError, ValueError):
            fps = 0.0
        if fps <= 0.0:
            missing.append("fps")
        else:
            for cond in fps_conds:
                if not _compare_num(fps, str(cond["op"]), float(cond["value"])):
                    return False, []

    ch_conds = matchers.get("channels") or []
    if ch_conds:
        raw_chs = ctx.get("channels_list")
        if raw_chs is None and ctx.get("channels") is not None:
            raw_chs = [ctx.get("channels")]
        if raw_chs is None:
            missing.append("channels")
        else:
            ch_vals: list[int] = []
            for item in raw_chs:
                if item is not None and not isinstance(item, bool):
                    try:
                        ch_vals.append(int(item))
                    except (TypeError, ValueError):
                        pass
            if not ch_vals and not probed:
                missing.append("channels")
            else:
                max_ch = max(ch_vals) if ch_vals else 0
                for cond in ch_conds:
                    if not _compare_num(float(max_ch), str(cond["op"]), float(cond["value"])):
                        return False, []

    al_wanted = matchers.get("alang") or []
    if al_wanted:
        raw_al = ctx.get("alangs")
        if raw_al is None:
            missing.append("alang")
        else:
            norm_al = {_norm_lang_token(l) for l in raw_al if l}
            if not any(l in norm_al for l in al_wanted):
                return False, []

    sl_wanted = matchers.get("slang") or []
    if sl_wanted:
        raw_sl = ctx.get("slangs")
        if raw_sl is None:
            missing.append("slang")
        else:
            norm_sl = {_norm_lang_token(l) for l in raw_sl if l}
            if not any(l in norm_sl for l in sl_wanted):
                return False, []

    if missing:
        return False, missing
    return True, []


def evaluate_autorules(
    context: dict[str, Any],
    rules: list[dict[str, Any]] | None = None,
    *,
    stage: str = "all",
    explicit_fields: Iterable[str] | None = None,
    path: str | None = None,
) -> dict[str, Any]:
    """Evaluate ordered autorules against `context`.

    Stages:
      - `"enqueue"`: evaluates rules without probe-only matchers (`chat`/`re`/`size`).
        Rules needing `height`/`dur` are returned in `pending_probe_rules` if their
        enqueue-time matchers pass.
      - `"post_probe"`: evaluates all rules in priority order using full context
        (including `height` and `duration`).
      - `"all"`: evaluates all rules in priority order; rules lacking `height`/`dur`
        in `context` are reported in `pending_probe_rules`.

    Precedence:
      - Fields in `explicit_fields` (user CLI flags) are NEVER overridden.
      - Among matching rules, earlier rules (lower index) win per action field.
    """
    rule_list = load_autorules(path=path) if rules is None else list(rules)
    explicit_set = {str(f).strip().lower() for f in (explicit_fields or ()) if f}
    norm_stage = str(stage or "all").strip().lower()

    if (
        norm_stage != "enqueue"
        and not context.get("category")
        and any(r.get("matchers", {}).get("category") for r in rule_list)
    ):
        from bot.config import _bot
        from bot.utils.content_classifier import classify

        kind, _ = classify(
            context.get("filename") or "",
            context.get("media_profile") or context.get("probe") or {},
            overrides=_bot.classifier_overrides,
        )
        if kind != "general" or norm_stage == "post_probe":
            context = dict(context, category=kind)
    resolved_actions: dict[str, Any] = {}
    raw_actions: dict[str, Any] = {}
    action_sources: dict[str, int] = {}
    skipped_explicit: list[str] = []
    matched_rules: list[dict[str, Any]] = []
    pending_probe_rules: list[dict[str, Any]] = []

    for idx_1, rule in enumerate(rule_list, start=1):
        matchers = rule.get("matchers") if isinstance(rule.get("matchers"), dict) else {}
        actions = rule.get("actions") if isinstance(rule.get("actions"), dict) else {}
        if not actions:
            continue

        if not _matches_enqueue_conditions(matchers, context):
            continue

        has_probe = rule_has_probe_matchers(rule)
        if norm_stage == "enqueue" and has_probe:
            pending_fields = [k for k in _PROBE_MATCHER_KEYS if matchers.get(k) is not None and matchers.get(k) != []]
            pending_probe_rules.append({"index": idx_1, "rule": rule, "missing_fields": pending_fields})
            continue

        if has_probe:
            probe_ok, missing_fields = _matches_probe_conditions(matchers, context)
            if not probe_ok:
                if missing_fields:
                    pending_probe_rules.append({"index": idx_1, "rule": rule, "missing_fields": missing_fields})
                continue

        applied_here: dict[str, Any] = {}
        for k, v in actions.items():
            if k not in raw_actions:
                raw_actions[k] = v
            if k in explicit_set:
                if k not in skipped_explicit:
                    skipped_explicit.append(k)
                continue
            if k not in resolved_actions:
                resolved_actions[k] = v
                action_sources[k] = idx_1
                applied_here[k] = v

        matched_rules.append(
            {
                "index": idx_1,
                "rule": rule,
                "applied_actions": applied_here,
            }
        )

    return {
        "actions": resolved_actions,
        "raw_actions": raw_actions,
        "action_sources": action_sources,
        "skipped_explicit": skipped_explicit,
        "matched_rules": matched_rules,
        "pending_probe_rules": pending_probe_rules,
    }


def apply_autorule_actions_to_meta(
    meta: dict[str, Any],
    actions: dict[str, Any],
    *,
    explicit_fields: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Apply evaluated autorule actions onto a `queue_meta` dict without overriding `explicit_fields`.

    Returns a dict of fields that were applied.
    """
    explicit_set = {str(f).strip().lower() for f in (explicit_fields or ()) if f}
    applied: dict[str, Any] = {}

    if "preset" in actions and "preset" not in explicit_set:
        meta["preset"] = str(actions["preset"])
        applied["preset"] = meta["preset"]

    if "target" in actions and "target" not in explicit_set:
        try:
            t_bytes, t_label = parse_target_size_spec(actions["target"])
            meta["target_size_bytes"] = int(t_bytes)
            meta["target_size_label"] = str(t_label)
            applied["target"] = str(actions["target"])
        except ValueError as exc:
            LOGS.warning(f"[autorule] Skipping invalid target action {actions['target']!r}: {exc}")

    for key in JOB_PRESENTATION_KEYS:
        if key in actions and key not in explicit_set:
            meta[key] = applied[key] = validate(key, actions[key])

    if "spoiler" in actions and "spoiler" not in explicit_set:
        meta["spoiler"] = bool(actions["spoiler"])
        applied["spoiler"] = meta["spoiler"]

    if "pri" in actions and "pri" not in explicit_set:
        pri_int = PRIORITY_CANON_TO_INT.get(str(actions["pri"]).lower(), 1)
        if pri_int != 1:
            meta["priority"] = pri_int
        else:
            meta.pop("priority", None)
        applied["pri"] = str(actions["pri"]).lower()

    if "autocrop" in actions and "autocrop" not in explicit_set:
        meta["autocrop"] = bool(actions["autocrop"])
        applied["autocrop"] = meta["autocrop"]

    if "tonemap" in actions and "tonemap" not in explicit_set:
        meta["tonemap"] = str(actions["tonemap"]).lower()
        applied["tonemap"] = meta["tonemap"]

    if "norm" in actions and "norm" not in explicit_set:
        n_val = actions["norm"]
        if n_val is False:
            meta["norm"] = False
            applied["norm"] = False
        else:
            meta["norm"] = n_val
            applied["norm"] = n_val

    if "hardsub" in actions and "hardsub" not in explicit_set:
        hs_val = actions["hardsub"]
        if hs_val is False:
            meta["hardsub"] = False
            applied["hardsub"] = False
        else:
            meta["hardsub"] = str(hs_val)
            applied["hardsub"] = meta["hardsub"]

    if "wm" in actions and "wm" not in explicit_set:
        meta["watermark"] = bool(actions["wm"])
        applied["wm"] = meta["watermark"]

    if "fchannel" in actions and "fchannel" not in explicit_set:
        meta["fchannel"] = int(actions["fchannel"])
        applied["fchannel"] = meta["fchannel"]

    if "skip" in actions and "skip" not in explicit_set:
        meta["skip"] = str(actions["skip"]).lower()
        applied["skip"] = meta["skip"]

    return applied


def extract_forward_chat_id(message: Any) -> int | None:
    """Extract forwarded source chat ID cleanly across Pyrogram, wzgram, and Telethon messages."""
    if message is None:
        return None
    # Pyrogram v2.1+ / wzgram / Bot API 7: prefer `forward_origin` before deprecated `forward_from_chat`
    forig = getattr(message, "forward_origin", None)
    if forig is not None:
        for attr in ("chat", "sender_chat"):
            obj = getattr(forig, attr, None)
            cid = getattr(obj, "id", None) if obj is not None else None
            if isinstance(cid, int) and not isinstance(cid, bool):
                return cid
    # Fall back to legacy `forward_from_chat` only when it is not a deprecated Pyrogram/wzgram property
    # wrapping `forward_origin` (which emits a warning on every access).
    is_deprecated_prop = isinstance(
        getattr(type(message), "forward_from_chat", None), property
    ) and hasattr(message, "forward_origin")
    if not is_deprecated_prop:
        ffc = getattr(message, "forward_from_chat", None)
        if ffc is not None:
            cid = getattr(ffc, "id", None)
            if isinstance(cid, int) and not isinstance(cid, bool):
                return cid
    # Telethon: message.forward.chat_id or message.fwd_from.from_id
    fwd = getattr(message, "forward", None)
    if fwd is not None:
        cid = getattr(fwd, "chat_id", None)
        if isinstance(cid, int) and not isinstance(cid, bool):
            return cid
    fwd_from = getattr(message, "fwd_from", None)
    if fwd_from is not None:
        from_id = getattr(fwd_from, "from_id", None)
        chan_id = getattr(from_id, "channel_id", None) if from_id is not None else None
        if isinstance(chan_id, int) and not isinstance(chan_id, bool) and chan_id > 0:
            return int(f"-100{chan_id}")
        chat_id = getattr(from_id, "chat_id", None) if from_id is not None else None
        if isinstance(chat_id, int) and not isinstance(chat_id, bool) and chat_id > 0:
            return -chat_id
    return None


def extract_message_autorule_context(
    message: Any,
    *,
    filename: str | None = None,
    chat_id: int | None = None,
) -> dict[str, Any]:
    """Build an autorule evaluation context dict from a Pyrogram or Telethon media message."""
    cid = chat_id
    if cid is None:
        chat_obj = getattr(message, "chat", None)
        raw_cid = getattr(chat_obj, "id", None) if chat_obj is not None else None
        if raw_cid is None:
            raw_cid = getattr(message, "chat_id", None)
        if isinstance(raw_cid, int) and not isinstance(raw_cid, bool):
            cid = raw_cid

    fwd_cid = extract_forward_chat_id(message)

    # Media object across Pyrogram (video/document) and Telethon (file)
    media = getattr(message, "video", None) or getattr(message, "document", None)
    tele_file = getattr(message, "file", None)

    fname = filename
    if not fname:
        if media is not None:
            fname = getattr(media, "file_name", None)
        if not fname and tele_file is not None:
            fname = getattr(tele_file, "name", None)
        fname = str(fname or "")

    size_bytes = 0
    if media is not None:
        raw_sz = getattr(media, "file_size", 0)
        if isinstance(raw_sz, int) and not isinstance(raw_sz, bool) and raw_sz > 0:
            size_bytes = raw_sz
    if size_bytes <= 0 and tele_file is not None:
        raw_sz = getattr(tele_file, "size", 0)
        if isinstance(raw_sz, int) and not isinstance(raw_sz, bool) and raw_sz > 0:
            size_bytes = raw_sz

    height: int | None = None
    for obj in (media, tele_file):
        if obj is None:
            continue
        raw_h = getattr(obj, "height", None)
        if isinstance(raw_h, int) and not isinstance(raw_h, bool) and raw_h > 0:
            height = raw_h
            break

    duration: float | None = None
    for obj in (media, tele_file):
        if obj is None:
            continue
        raw_d = getattr(obj, "duration", None)
        if isinstance(raw_d, (int, float)) and not isinstance(raw_d, bool) and raw_d > 0:
            duration = float(raw_d)
            break

    return {
        "chat_id": cid,
        "forward_from_chat_id": fwd_cid,
        "filename": str(fname or ""),
        "size_bytes": size_bytes,
        "height": height,
        "duration": duration,
    }


def format_autorule_list_html(rules: list[dict[str, Any]]) -> str:
    """Render Telegram HTML summary of ordered autorules for `/autorule list`."""
    if not rules:
        return (
            "<b>🧭 Auto-Rules</b> (<code>0</code> configured)\n\n"
            "<i>No rules configured yet.</i>\n\n"
            "<b>Example:</b>\n"
            "<code>/autorule add chat:-100123456 size&gt;2.5G -&gt; preset=anime10 target=tg2g spoiler=on</code>"
        )
    lines = [f"<b>🧭 Declarative Auto-Rules</b> (<code>{len(rules)}</code> ordered)", ""]
    for idx, rule in enumerate(rules, start=1):
        summary = rule.get("raw") or format_rule_summary(rule)
        stage_tag = " [post-probe]" if rule_has_probe_matchers(rule) else ""
        lines.append(f"<b>{idx}.</b> <code>{html_escape(summary)}</code><i>{stage_tag}</i>")
    lines.extend(
        [
            "",
            "<i>Rules run in order (first match per action wins; explicit CLI flags always take priority).</i>",
            "<i>Commands: <code>/autorule add &lt;matchers&gt; -&gt; &lt;actions&gt;</code> · "
            "<code>/autorule del &lt;idx&gt;</code> · <code>/autorule test</code> (reply to video)</i>",
        ]
    )
    return "\n".join(lines)


def format_autorule_test_html(ctx: dict[str, Any], eval_res: dict[str, Any]) -> str:
    """Render Telegram HTML dry-run preview for `/autorule test`."""
    fname = str(ctx.get("filename") or "(unknown)")
    sz_b = int(ctx.get("size_bytes") or 0)
    sz_lbl = hbs(sz_b) if sz_b > 0 else "unknown"
    h_val = ctx.get("height")
    d_val = ctx.get("duration")
    h_lbl = f"{h_val}p" if h_val else "unknown (post-probe)"
    d_lbl = f"{int(round(float(d_val)))}s ({float(d_val) / 60.0:.1f}m)" if d_val else "unknown (post-probe)"

    lines = [
        "<b>🧪 Auto-Rule Dry-Run Preview</b>",
        f"• <b>File:</b> <code>{html_escape(fname[:120])}</code>",
        f"• <b>Chat:</b> <code>{html_escape(str(ctx.get('chat_id')))}</code>"
        + (
            f" | <b>Forwarded From:</b> <code>{html_escape(str(ctx.get('forward_from_chat_id')))}</code>"
            if ctx.get("forward_from_chat_id") is not None
            else ""
        ),
        f"• <b>Size:</b> <code>{html_escape(sz_lbl)}</code> | <b>Height:</b> <code>{html_escape(h_lbl)}</code> | "
        f"<b>Duration:</b> <code>{html_escape(d_lbl)}</code>",
        "",
    ]

    matched = eval_res.get("matched_rules") or []
    actions = eval_res.get("actions") or {}
    sources = eval_res.get("action_sources") or {}
    pending = eval_res.get("pending_probe_rules") or []

    if matched:
        lines.append(f"<b>✅ Matched Rules ({len(matched)}):</b>")
        for m in matched:
            r_raw = m["rule"].get("raw") or format_rule_summary(m["rule"])
            lines.append(f"• <b>#{m['index']}:</b> <code>{html_escape(r_raw)}</code>")
        lines.append("")
        lines.append("<b>🎯 Effective Actions:</b>")
        for k, v in actions.items():
            v_str = ("on" if v else "off") if isinstance(v, bool) else str(v)
            src_i = sources.get(k)
            src_lbl = f" <i>(from #{src_i})</i>" if src_i else ""
            lines.append(f"• <code>{html_escape(k)}={html_escape(v_str)}</code>{src_lbl}")
    else:
        lines.append("<i>ℹ️ No rules matched the available metadata.</i>")

    if pending:
        lines.append("")
        lines.append(f"<b>⏳ Deferred Until Post-Probe ({len(pending)}):</b>")
        for p in pending:
            r_raw = p["rule"].get("raw") or format_rule_summary(p["rule"])
            m_fields = p.get("missing_fields") or []
            note_txt = f"deferred until probe: {', '.join(str(f) for f in m_fields)}" if m_fields else "deferred until probe"
            lines.append(f"• <b>#{p['index']}:</b> <code>{html_escape(r_raw)}</code> <i>({html_escape(note_txt)})</i>")

    return "\n".join(lines)


def preview_autorule_impact(proposed_rules: list[dict], current_rules: list[dict], queue_snapshot: list[dict]) -> dict:
    """Compare cached decisions, keeping unresolved actions separate."""
    changed = []
    fields = {}
    unknown = 0
    unchanged = 0
    for row in queue_snapshot:
        explicit = row.get("explicit_fields") or ()
        before, after = (
            evaluate_autorules(row, rules, explicit_fields=explicit)
            for rules in (current_rules, proposed_rules)
        )
        if any(
            key not in explicit and result["action_sources"].get(key, float("inf")) > pending["index"]
            for result in (before, after)
            for pending in result["pending_probe_rules"]
            for key in pending["rule"]["actions"]
        ):
            unknown += 1
            continue
        old, new = before["actions"], after["actions"]
        delta = {k: (old.get(k), new.get(k)) for k in sorted(old.keys() | new.keys()) if old.get(k) != new.get(k)}
        if not delta:
            unchanged += 1
            continue
        changed.append({"filename": row.get("filename", ""), "fields": delta})
        for key in delta:
            fields[key] = fields.get(key, 0) + 1
    return {"changed_items": changed, "field_counts": fields, "samples": changed[:5],
            "needs_probe_count": unknown, "unchanged_count": unchanged}


def autorule_revision(rules: list[dict]) -> str:
    import hashlib

    return hashlib.sha256(json.dumps(rules, sort_keys=True).encode()).hexdigest()


def apply_autorule_proposal(spec: str, expected_revision: str) -> bool:
    with _autorules_lock:
        rules = load_autorules()
        if autorule_revision(rules) != expected_revision:
            return False
        save_autorules([*rules, parse_autorule_spec(spec)])
        return True
