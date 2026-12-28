"""Filter expression parser, matcher, and 1-step undo store for /qfilter, /qbulk, /qundo."""

from __future__ import annotations

import asyncio
import contextvars
import copy
import math
import re
import secrets
import shlex
import time
from collections import OrderedDict
from collections.abc import Iterable
from typing import Any

_SIZE_RE = re.compile(
    r"^size\s*(>=|<=|>|<|=)\s*(\d+(?:\.\d+)?)\s*([kmgt]?i?b?)?$",
    re.IGNORECASE,
)
_RANGE_RE = re.compile(r"^(\d+)\s*-\s*(\d+)$")

_UNIT_MULT = {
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

_PRI_NAMES = {
    "high": 2,
    "hi": 2,
    "h": 2,
    "2": 2,
    "normal": 1,
    "norm": 1,
    "med": 1,
    "n": 1,
    "1": 1,
    "low": 0,
    "lo": 0,
    "l": 0,
    "0": 0,
}

_UNDO_SNAPSHOT: dict[str, Any] | None = None
_UNDO_TTL_S = 600.0
_UNDO_EXPIRY_HANDLE: asyncio.TimerHandle | None = None
_UNDO_EXPIRY_SEQ: int | None = None
_QFILTER_TOKENS: OrderedDict[str, dict[str, Any]] = OrderedDict()
_QFILTER_TOKEN_CAP = 32
_QFILTER_TOKEN_TTL = 1800.0
_COMPLETED_QIDS: OrderedDict[Any, int] = OrderedDict()
_COMPLETED_QID_CAP = 512
_LEDGER_SEQ: int = 0


def parse_size_bytes(raw_num: str, unit: str = "") -> int:
    val = float(raw_num)
    if val < 0:
        raise ValueError("Size threshold cannot be negative.")
    u = str(unit or "").strip().lower()
    mult = _UNIT_MULT.get(u)
    if mult is None:
        raise ValueError(f"Unknown size unit '{unit}'. Use B, K/M/G/T.")
    scaled = val * mult
    if not math.isfinite(scaled):
        raise ValueError("Size threshold must be finite and not too large.")
    return int(round(scaled))


_MAX_SAFE_REGEX_LEN = 256


def _is_nullable_ast(parsed: Any, rc: Any) -> bool:
    for op, av in parsed:
        if op in (rc.MAX_REPEAT, rc.MIN_REPEAT):
            min_c, _max_c, sub = av
            if min_c > 0 and not _is_nullable_ast(sub, rc):
                return False
        elif op == rc.SUBPATTERN:
            if not _is_nullable_ast(av[3], rc):
                return False
        elif op == rc.BRANCH:
            if not any(_is_nullable_ast(br, rc) for br in av[1]):
                return False
        elif op in (rc.ASSERT, rc.ASSERT_NOT):
            continue
        else:
            return False
    return True


def _leading_atoms(parsed: Any, rc: Any) -> tuple[set[str], bool]:
    """Return (leading atom keys, has_ambiguous_wildcard) after unwrapping optional repeats/groups."""
    atoms: set[str] = set()
    ambiguous = False
    for op, av in parsed:
        if op in (rc.MAX_REPEAT, rc.MIN_REPEAT):
            min_c, _max_c, sub = av
            sub_atoms, sub_amb = _leading_atoms(sub, rc)
            atoms.update(sub_atoms)
            if sub_amb:
                ambiguous = True
            if min_c > 0 and not _is_nullable_ast(sub, rc):
                return atoms, ambiguous
        elif op == rc.SUBPATTERN:
            sub_atoms, sub_amb = _leading_atoms(av[3], rc)
            atoms.update(sub_atoms)
            if sub_amb:
                ambiguous = True
            if not _is_nullable_ast(av[3], rc):
                return atoms, ambiguous
        elif op == rc.BRANCH:
            for br in av[1]:
                br_atoms, br_amb = _leading_atoms(br, rc)
                atoms.update(br_atoms)
                if br_amb:
                    ambiguous = True
            if not any(_is_nullable_ast(br, rc) for br in av[1]):
                return atoms, ambiguous
        elif op in (rc.ASSERT, rc.ASSERT_NOT):
            continue
        elif op in (rc.ANY, rc.IN, rc.CATEGORY, rc.NOT_LITERAL):
            return atoms, True
        else:
            atoms.add(repr((op, av)))
            return atoms, ambiguous
    return atoms, ambiguous


def _ast_has_redos(parsed: Any, *, in_repeat: bool = False) -> bool:
    """Detect nested quantifiers, backrefs in repeats, and overlapping/nullable alternation inside repeats."""
    import re._constants as rc

    for op, av in parsed:
        if op in (rc.MAX_REPEAT, rc.MIN_REPEAT):
            _min_c, max_c, sub = av
            repeats_many = max_c == rc.MAXREPEAT or max_c > 1
            if in_repeat and repeats_many:
                return True
            if repeats_many and _ast_has_redos(sub, in_repeat=True):
                return True
            if not repeats_many and _ast_has_redos(sub, in_repeat=in_repeat):
                return True
        elif op == rc.SUBPATTERN:
            if _ast_has_redos(av[3], in_repeat=in_repeat):
                return True
        elif op == rc.BRANCH:
            branches = av[1]
            if in_repeat and len(branches) >= 2:
                seen_atoms: set[str] = set()
                for br in branches:
                    if not br or _is_nullable_ast(br, rc):
                        return True
                    if _ast_has_redos(br, in_repeat=True):
                        return True
                    br_atoms, br_amb = _leading_atoms(br, rc)
                    if br_amb or (seen_atoms & br_atoms):
                        return True
                    seen_atoms.update(br_atoms)
            else:
                for br in branches:
                    if _ast_has_redos(br, in_repeat=in_repeat):
                        return True
        elif op == rc.GROUPREF and in_repeat:
            return True
        elif op in (rc.ASSERT, rc.ASSERT_NOT):
            if _ast_has_redos(av[1], in_repeat=in_repeat):
                return True
    return False


def compile_safe_regex(pattern: str, flags: int = re.IGNORECASE, *, max_len: int = _MAX_SAFE_REGEX_LEN) -> re.Pattern[str]:
    """Compile a user-supplied regex after enforcing length caps and rejecting catastrophic backtracking."""
    import re._parser as rp

    pat = str(pattern or "")
    if not pat:
        raise ValueError("Regex pattern cannot be empty.")
    if len(pat) > max_len:
        raise ValueError(f"Regex pattern exceeds {max_len} characters.")
    try:
        parsed = rp.parse(pat, flags)
    except re.error as exc:
        raise ValueError(f"Invalid regex `{pat}`: {exc}") from exc
    if _ast_has_redos(parsed):
        raise ValueError(f"Unsafe regex `{pat}`: nested or ambiguous quantifiers are not allowed.")
    return re.compile(pat, flags)


def _target_spec_bytes(value: str) -> int:
    from bot.utils.target_size import parse_target_size_spec

    # Older queue snapshots may only have the formatted Telegram target label.
    spec = "tg2g" if value.endswith(" (tg2g)") else value
    try:
        return parse_target_size_spec(spec)[0]
    except OverflowError:
        raise ValueError("Invalid target size.") from None


def parse_queue_filter(expr: str) -> list[dict[str, Any]]:
    """Parse `/qfilter` / `/qbulk` query expression into AND-combined filter clauses."""
    raw = str(expr or "").strip()
    if not raw:
        raise ValueError("Filter expression cannot be empty.")
    try:
        tokens = shlex.split(raw)
    except ValueError:
        tokens = raw.split()
    if not tokens:
        raise ValueError("Filter expression cannot be empty.")

    clauses: list[dict[str, Any]] = []
    for tok in tokens:
        low = tok.lower()

        if low.startswith(("host:", "domain:", "status:")):
            key, value = low.split(":", 1)
            if not value or (key == "status" and value not in ("pending","queued","paused","active")):
                raise ValueError("Expected host:example.org or status:pending|paused|active")
            clauses.append({"kind": "status" if key == "status" else "host", "value": value, "raw": tok})
            continue

        if low.startswith("re:"):
            pat_str = tok[3:]
            if not pat_str:
                raise ValueError("Regex clause `re:` requires a pattern.")
            compiled = compile_safe_regex(pat_str, re.IGNORECASE)
            clauses.append({"kind": "regex", "pattern": compiled, "raw": tok})
            continue

        if low.startswith("preset:") or low.startswith("pre:"):
            val = tok.split(":", 1)[1].strip().lower()
            clauses.append({"kind": "preset", "value": val, "raw": tok})
            continue

        if low.startswith("target:"):
            val = tok.split(":", 1)[1].strip().lower()
            threshold = None if val in ("none", "off", "-", "any", "*") else _target_spec_bytes(val)
            clauses.append({"kind": "target", "value": val, "bytes": threshold, "raw": tok})
            continue

        if low.startswith("spoiler:"):
            val = tok.split(":", 1)[1].strip().lower()
            if val in ("on", "true", "1", "yes"):
                clauses.append({"kind": "spoiler", "value": True, "raw": tok})
            elif val in ("off", "false", "0", "no"):
                clauses.append({"kind": "spoiler", "value": False, "raw": tok})
            else:
                raise ValueError(f"Invalid spoiler value '{val}'. Use spoiler:on or spoiler:off.")
            continue

        if low.startswith("pri:") or low.startswith("priority:"):
            val = tok.split(":", 1)[1].strip().lower()
            if val not in _PRI_NAMES:
                raise ValueError(f"Invalid priority '{val}'. Use pri:high, pri:normal, or pri:low.")
            clauses.append({"kind": "priority", "value": _PRI_NAMES[val], "raw": tok})
            continue

        if low.startswith("range:"):
            rng_raw = tok.split(":", 1)[1].strip()
            m_rng = _RANGE_RE.match(rng_raw)
            if not m_rng:
                raise ValueError(f"Invalid range '{rng_raw}'. Use range:start-end (e.g. range:50-120).")
            lo_i, hi_i = int(m_rng.group(1)), int(m_rng.group(2))
            if hi_i < lo_i:
                lo_i, hi_i = hi_i, lo_i
            clauses.append({"kind": "range", "start": lo_i, "end": hi_i, "raw": tok})
            continue

        m_sz = _SIZE_RE.match(tok)
        if m_sz:
            op = m_sz.group(1)
            threshold = parse_size_bytes(m_sz.group(2), m_sz.group(3) or "")
            clauses.append({"kind": "size", "op": op, "bytes": threshold, "raw": tok})
            continue

        clauses.append({"kind": "text", "value": tok.casefold(), "raw": tok})

    return clauses


def queue_item_size_bytes(meta: dict[str, Any]) -> int:
    """Return a known positive byte count, or zero for unavailable metadata."""
    value = meta.get("size_bytes")
    if value is None or isinstance(value, bool):
        return 0
    try:
        return max(0, int(value))
    except (TypeError, ValueError, OverflowError):
        return 0


def _item_matches_clause(
    idx: int,
    name: str,
    meta: dict[str, Any],
    clause: dict[str, Any],
) -> bool:
    kind = clause["kind"]
    if kind == "text":
        return clause["value"] in str(name or "").casefold()
    if kind == "regex":
        return bool(clause["pattern"].search(str(name or "")))
    if kind == "preset":
        cur = str(meta.get("preset") or "").strip().lower()
        want = clause["value"]
        if want in ("none", "default", "-"):
            return not cur
        if want in ("any", "*"):
            return bool(cur)
        return cur == want
    if kind == "target":
        label = str(meta.get("target_size_label") or "").strip().lower()
        want = clause["value"]
        try:
            size = int(meta.get("target_size_bytes") or 0)
        except (TypeError, ValueError, OverflowError):
            size = 0
        present = size > 0 or bool(label)
        if want in ("none", "off", "-"):
            return not present
        if want in ("any", "*"):
            return present
        if size <= 0 and label:
            try:
                size = _target_spec_bytes(label)
            except ValueError:
                return False
        return size == clause["bytes"]
    if kind == "spoiler":
        return bool(meta.get("spoiler", False)) is bool(clause["value"])
    if kind == "priority":
        raw_priority = meta.get("priority", 1)
        # Match the queue scheduler's normal-priority fallback for legacy rows.
        try:
            cur_pri = 1 if isinstance(raw_priority, bool) else int(raw_priority)
        except (ValueError, TypeError, OverflowError):
            cur_pri = 1
        return cur_pri == int(clause["value"])
    if kind == "range":
        return int(clause["start"]) <= idx <= int(clause["end"])
    if kind == "size":
        sz = queue_item_size_bytes(meta)
        if sz <= 0:
            return False
        op = clause["op"]
        thr = int(clause["bytes"])
        if op == ">":
            return sz > thr
        if op == ">=":
            return sz >= thr
        if op == "<":
            return sz < thr
        if op == "<=":
            return sz <= thr
        return sz == thr
    return False


def match_queue_items(
    items: list[tuple[Any, Any]],
    meta_map: dict[Any, Any] | None,
    expr: str,
    *,
    active_id: Any = None,
    in_flight_qids: Iterable[Any] | None = None,
    include_active: bool = False,
) -> list[tuple[int, Any, Any]]:
    """Return `[(queue_index, key, entry), ...]` matching all clauses in `expr`."""
    clauses = parse_queue_filter(expr)
    m_map = meta_map if isinstance(meta_map, dict) else {}
    in_flight_set = set(in_flight_qids) if in_flight_qids else set()
    matched: list[tuple[int, Any, Any]] = []
    from bot.utils.queue_scheduler import job_host
    for idx, (key, entry) in enumerate(items):
        if not include_active:
            if idx == 0 or (active_id is not None and key == active_id) or key in in_flight_set:
                continue
        fname = str(entry[0]) if isinstance(entry, (list, tuple)) and entry else ""
        meta = m_map.get(key) if isinstance(m_map.get(key), dict) else {}
        status = "active" if key == active_id or key in in_flight_set else "paused" if meta.get("host_paused") else "queued"
        if all(
            job_host(entry,meta) == c["value"].removeprefix("www.") if c["kind"] == "host" else
            (status == c["value"] or (c["value"] == "pending" and status == "queued")) if c["kind"] == "status" else
            _item_matches_clause(idx, fname, meta, c) for c in clauses
        ):
            matched.append((idx, key, entry))
    return matched


def record_completed_qid(qid: Any) -> None:
    """Record a completed/skipped queue ID in the bounded monotonic completion ledger."""
    global _LEDGER_SEQ
    if qid is None:
        return
    _LEDGER_SEQ += 1
    # Keep the current snapshot safe even after bounded ledger eviction.
    if _UNDO_SNAPSHOT and qid in _UNDO_SNAPSHOT["deleted_keys"]:
        _UNDO_SNAPSHOT["removed_again"].add(qid)
    _COMPLETED_QIDS[qid] = _LEDGER_SEQ
    _COMPLETED_QIDS.move_to_end(qid)
    while len(_COMPLETED_QIDS) > _COMPLETED_QID_CAP:
        _COMPLETED_QIDS.popitem(last=False)


def get_completed_qids_since_snapshot(snap: dict[str, Any] | None) -> set[Any]:
    """Return queue IDs completed/skipped strictly after `snap` was recorded."""
    if not isinstance(snap, dict):
        return set()
    snap_seq = int(snap.get("seq") or 0)
    return {k for k, done_seq in _COMPLETED_QIDS.items() if done_seq > snap_seq}


def _cancel_undo_expiry() -> None:
    global _UNDO_EXPIRY_HANDLE, _UNDO_EXPIRY_SEQ
    if _UNDO_EXPIRY_HANDLE is not None:
        _UNDO_EXPIRY_HANDLE.cancel()
    _UNDO_EXPIRY_HANDLE = None
    _UNDO_EXPIRY_SEQ = None


def _expire_undo_snapshot(seq: int) -> None:
    global _UNDO_SNAPSHOT, _UNDO_EXPIRY_HANDLE, _UNDO_EXPIRY_SEQ
    if _UNDO_EXPIRY_SEQ != seq:
        return
    _UNDO_EXPIRY_HANDLE = None
    _UNDO_EXPIRY_SEQ = None
    snapshot = _UNDO_SNAPSHOT
    if snapshot is not None and snapshot["seq"] == seq:
        _UNDO_SNAPSHOT = None


def _schedule_undo_expiry(seq: int) -> None:
    global _UNDO_EXPIRY_HANDLE, _UNDO_EXPIRY_SEQ
    _cancel_undo_expiry()
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        # Synchronous callers still have the normal expiry-on-lookup path.
        return
    # Only retain the sequence, not the potentially large snapshot or any
    # request context. Each new snapshot replaces a single expiry callback.
    _UNDO_EXPIRY_HANDLE = loop.call_later(
        _UNDO_TTL_S, _expire_undo_snapshot, seq, context=contextvars.Context()
    )
    _UNDO_EXPIRY_SEQ = seq


def save_queue_undo_snapshot(
    queue: dict[Any, Any],
    queue_meta: dict[Any, Any],
    label: str,
    *,
    batches=None,
    deleted_keys=(),
    action=None,
    matched_keys=(),
    now: float | None = None,
) -> dict[str, Any]:
    """Store a single 10-minute undo snapshot before a destructive/bulk queue mutation."""
    global _UNDO_SNAPSHOT, _LEDGER_SEQ
    ts = time.time() if now is None else float(now)
    _LEDGER_SEQ += 1
    snap = {
        "ts": ts,
        "seq": _LEDGER_SEQ,
        "label": str(label or "bulk operation"),
        "deleted_keys": set(deleted_keys),
        "action": action,
        "matched_keys": set(matched_keys),
        "removed_again": set(),
        "batches": copy.deepcopy(batches or {}),
        "queue_items": copy.deepcopy(list((queue or {}).items())),
        "queue_meta": copy.deepcopy(dict(queue_meta or {})),
    }
    _UNDO_SNAPSHOT = snap
    _schedule_undo_expiry(snap['seq'])
    return snap


def clear_undo_snapshot_on_pressure(threshold_pct: float = 80.0) -> bool:
    """Drop `_UNDO_SNAPSHOT` when container memory pressure meets or exceeds `threshold_pct`."""
    global _UNDO_SNAPSHOT
    if _UNDO_SNAPSHOT is None:
        return False
    try:
        from bot.utils.telemetry import read_container_memory

        mem = read_container_memory()
        pct = float(mem.get("pressure_pct", mem.get("pct", 0.0)) or 0.0)
        if pct >= float(threshold_pct):
            _UNDO_SNAPSHOT = None
            return True
    except (OSError, ValueError, TypeError, KeyError, RuntimeError):
        pass
    return False


def peek_queue_undo_snapshot(
    *,
    max_age_s: float = 600.0,
    now: float | None = None,
) -> dict[str, Any] | None:
    """Return current undo snapshot if present and within `max_age_s`, else None."""
    global _UNDO_SNAPSHOT
    if _UNDO_SNAPSHOT is None:
        _cancel_undo_expiry()
        return None
    if clear_undo_snapshot_on_pressure(80.0):
        _cancel_undo_expiry()
        return None
    ref = time.time() if now is None else float(now)
    if (ref - float(_UNDO_SNAPSHOT.get("ts", 0.0))) > float(max_age_s):
        _UNDO_SNAPSHOT = None
        _cancel_undo_expiry()
        return None
    return _UNDO_SNAPSHOT


def pop_queue_undo_snapshot(
    *,
    max_age_s: float = 600.0,
    now: float | None = None,
) -> dict[str, Any] | None:
    """Pop and return the undo snapshot if valid and unexpired, else None."""
    global _UNDO_SNAPSHOT
    snap = peek_queue_undo_snapshot(max_age_s=max_age_s, now=now)
    _UNDO_SNAPSHOT = None
    _cancel_undo_expiry()
    return snap


def clear_queue_undo_snapshot() -> None:
    global _UNDO_SNAPSHOT
    _UNDO_SNAPSHOT = None
    _cancel_undo_expiry()
    _COMPLETED_QIDS.clear()


def register_qfilter_token(expr: str, user_id: Any, reviewed_ids=None) -> str:
    """Register compact token for `/qfilter` inline Promote/Remove buttons."""
    now = time.time()
    for k in list(_QFILTER_TOKENS.keys()):
        if (now - float(_QFILTER_TOKENS[k].get("ts", 0.0))) > _QFILTER_TOKEN_TTL:
            _QFILTER_TOKENS.pop(k, None)
    tok = secrets.token_hex(4)
    _QFILTER_TOKENS[tok] = {"expr": str(expr), "user_id": user_id, "ts": now}
    if reviewed_ids is not None:
        _QFILTER_TOKENS[tok].update(ids=frozenset(reviewed_ids), ttl=600.0)
    while len(_QFILTER_TOKENS) > _QFILTER_TOKEN_CAP:
        _QFILTER_TOKENS.popitem(last=False)
    return tok


def resolve_qfilter_token(tok: str, *, consume: bool = False) -> dict[str, Any] | None:
    entry = _QFILTER_TOKENS.get(str(tok or "").strip())
    if not entry:
        return None
    if (time.time() - float(entry.get("ts", 0.0))) > entry.get("ttl", _QFILTER_TOKEN_TTL):
        _QFILTER_TOKENS.pop(str(tok or "").strip(), None)
        return None
    if consume:
        _QFILTER_TOKENS.pop(tok, None)
    return dict(entry)


QUEUE_VIEWS_FILE = ".queue_views.json"
_VIEW_NAME = re.compile(r"[a-z0-9_-]{1,24}")


def list_queue_views() -> dict[str, str]:
    import json
    from pathlib import Path

    try:
        raw = json.loads(Path(QUEUE_VIEWS_FILE).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(raw, dict):
        raise TypeError("Invalid saved view store")
    return {k: v for k, v in raw.items() if _VIEW_NAME.fullmatch(k) and isinstance(v, str)}


def save_queue_view(name: str, expr: str) -> None:
    import json

    from bot.utils.bot_utils import atomic_write_text

    if not _VIEW_NAME.fullmatch(name):
        raise ValueError("Use 1–24 lowercase letters, digits, underscores or hyphens.")
    if not expr.strip() or len(expr) > 512:
        raise ValueError("Use a filter of 1–512 characters.")
    parse_queue_filter(expr)
    views = list_queue_views()
    if name not in views and len(views) >= 20:
        raise ValueError("At most 20 views can be saved.")
    views[name] = expr
    atomic_write_text(QUEUE_VIEWS_FILE, json.dumps(views, ensure_ascii=False))


def delete_queue_view(name: str) -> bool:
    import json

    from bot.utils.bot_utils import atomic_write_text

    views = list_queue_views()
    if name not in views:
        return False
    del views[name]
    atomic_write_text(QUEUE_VIEWS_FILE, json.dumps(views, ensure_ascii=False))
    return True
