"""Declarative Auto-Rule Router (`/autorule`) with ordered persistence, validation, and 2-stage evaluation."""

from __future__ import annotations

import functools
import json
import math
import os
import re
import threading
import time
from typing import Any, Iterable, Optional

from bot import LOGS
from bot.utils.bot_utils import atomic_write_text, hbs
from bot.utils.preset_utils import normalize_preset_name
from bot.utils.target_size import parse_target_size_spec
from bot.utils.ui_utils import html_escape
from bot.utils.video_filters import VALID_HDR_MODES

AUTORULES_FILE = ".autorules.json"
_autorules_lock = threading.RLock()


@functools.lru_cache(maxsize=256)
def _compile_autorule_regex(pattern: str) -> re.Pattern[str]:
    """Compile and cache case-insensitive autorule regex patterns."""
    return re.compile(pattern, re.IGNORECASE)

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
    in_quote: Optional[str] = None
    last_arrow: Optional[tuple[int, int]] = None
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
    in_quote: Optional[str] = None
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

        raise ValueError(
            f"Unknown or malformed matcher {tok!r}. Supported: chat:<id>, re:<regex>, "
            "size>2.5G, height>=1080, dur>60m (or `*`)."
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
        elif k == "spoiler":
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
        else:
            raise ValueError(
                f"Unknown action {k!r}. Supported: preset, target, spoiler, pri, autocrop, tonemap."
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

    if not m_parts:
        m_parts.append("*")

    a_parts: list[str] = []
    for k in ("preset", "target", "spoiler", "pri", "autocrop", "tonemap"):
        if k not in actions:
            continue
        v = actions[k]
        if k in ("spoiler", "autocrop"):
            a_parts.append(f"{k}={'on' if v else 'off'}")
        else:
            a_parts.append(f"{k}={v}")

    return f"{' '.join(m_parts)} -> {' '.join(a_parts)}"


def rule_has_probe_matchers(rule: dict[str, Any]) -> bool:
    """Return True if rule depends on post-probe ffprobe fields (`height` or `dur`)."""
    matchers = rule.get("matchers") if isinstance(rule.get("matchers"), dict) else {}
    return bool((matchers.get("height") or []) or (matchers.get("dur") or []))


_VALID_MATCHER_KEYS = frozenset({"chat", "re", "size", "height", "dur"})
_VALID_ACTION_KEYS = frozenset({"preset", "target", "spoiler", "pri", "autocrop", "tonemap"})


def _normalize_loaded_rule(entry: Any) -> Optional[dict[str, Any]]:
    if isinstance(entry, str):
        try:
            return parse_autorule_spec(entry)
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
                elif ak in ("spoiler", "autocrop"):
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
            return parse_autorule_spec(raw)
        except ValueError:
            return None
    return None


def load_autorules(path: Optional[str] = None) -> list[dict[str, Any]]:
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
    path: Optional[str] = None,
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


def add_autorule(spec: str, *, path: Optional[str] = None) -> tuple[int, dict[str, Any]]:
    """Parse, validate, append a new ordered rule, persist, and return `(1_based_idx, rule)`."""
    rule = parse_autorule_spec(spec)
    with _autorules_lock:
        rules = load_autorules(path=path)
        rules.append(rule)
        saved = save_autorules(rules, path=path)
    return len(saved), saved[-1]


def delete_autorule(index_1based: int, *, path: Optional[str] = None) -> dict[str, Any]:
    """Delete rule at 1-based index `index_1based`, persist, and return the removed rule."""
    idx = int(index_1based)
    with _autorules_lock:
        rules = load_autorules(path=path)
        if idx < 1 or idx > len(rules):
            raise IndexError(f"Rule index {idx} out of range (1..{len(rules)}).")
        removed = rules.pop(idx - 1)
        save_autorules(rules, path=path)
    return removed


def clear_autorules(*, path: Optional[str] = None) -> int:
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
            except re.error:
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


def _matches_probe_conditions(matchers: dict[str, Any], ctx: dict[str, Any]) -> tuple[bool, bool]:
    """Evaluate `height` and `dur` matchers.

    Returns `(matched, missing_probe_data)`.
    """
    h_conds = matchers.get("height") or []
    if h_conds:
        raw_h = ctx.get("height")
        try:
            h = int(raw_h) if (raw_h is not None and not isinstance(raw_h, bool)) else 0
        except (TypeError, ValueError):
            h = 0
        if h <= 0:
            return False, True
        for cond in h_conds:
            if not _compare_num(float(h), str(cond["op"]), float(cond["value"])):
                return False, False

    d_conds = matchers.get("dur") or []
    if d_conds:
        raw_d = ctx.get("duration")
        try:
            dur = float(raw_d) if (raw_d is not None and not isinstance(raw_d, bool)) else 0.0
        except (TypeError, ValueError):
            dur = 0.0
        if dur <= 0.0:
            return False, True
        for cond in d_conds:
            if not _compare_num(dur, str(cond["op"]), float(cond["seconds"])):
                return False, False

    return True, False


def evaluate_autorules(
    context: dict[str, Any],
    rules: Optional[list[dict[str, Any]]] = None,
    *,
    stage: str = "all",
    explicit_fields: Optional[Iterable[str]] = None,
    path: Optional[str] = None,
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
            pending_probe_rules.append({"index": idx_1, "rule": rule})
            continue

        if has_probe:
            probe_ok, missing_probe = _matches_probe_conditions(matchers, context)
            if not probe_ok:
                if missing_probe:
                    pending_probe_rules.append({"index": idx_1, "rule": rule})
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
    explicit_fields: Optional[Iterable[str]] = None,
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

    return applied


def extract_forward_chat_id(message: Any) -> Optional[int]:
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
    filename: Optional[str] = None,
    chat_id: Optional[int] = None,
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

    height: Optional[int] = None
    for obj in (media, tele_file):
        if obj is None:
            continue
        raw_h = getattr(obj, "height", None)
        if isinstance(raw_h, int) and not isinstance(raw_h, bool) and raw_h > 0:
            height = raw_h
            break

    duration: Optional[float] = None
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
            lines.append(f"• <b>#{p['index']}:</b> <code>{html_escape(r_raw)}</code>")

    return "\n".join(lines)
