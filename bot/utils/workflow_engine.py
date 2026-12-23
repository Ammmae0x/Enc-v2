"""Composable Trigger -> Condition -> Action DAG workflow engine (backward-compatible with autorules)."""

from __future__ import annotations

import operator
import re
import threading
import time
from typing import Any

from bot.utils import autorule_utils, local_db_utils
from bot.utils.queue_query import compile_safe_regex

TRIGGERS = ("on_enqueue", "on_probe", "on_schedule", "manual")
ACTIONS = (
    "select_preset",
    "adaptive_per_title",
    "enable_preprocess",
    "set_priority",
    "set_target_size",
    "strip_tracks",
    "watermark",
    "quarantine",
)
FIELDS = (
    "size_mb",
    "height",
    "hdr",
    "codec",
    "duration_sec",
    "languages",
    "content_class",
    "nsfw",
    "predicted_savings_pct",
    "window",
    "name_regex",
)
OPS = {
    ">=": operator.ge,
    "<=": operator.le,
    ">": operator.gt,
    "<": operator.lt,
    "==": operator.eq,
    "!=": operator.ne,
}
STORE_KEY = "workflows"
MAX_WORKFLOWS = 64
MAX_DEPTH = 4

_lock = threading.RLock()
_workflows: list[dict[str, Any]] = []
_loaded = False


def is_enabled(state: Any = None) -> bool:
    if state is None:
        from bot.config import conf

        state = conf
    return bool(getattr(state, "workflow_engine_enabled", False))


def reset_memory(*, clear_loaded: bool = True) -> None:
    global _loaded
    with _lock:
        _workflows.clear()
        if clear_loaded:
            _loaded = False


def _ensure_loaded_locked() -> None:
    global _loaded
    if _loaded:
        return
    _loaded = True
    try:
        state, _ = local_db_utils._get_state_status()
        if state is None:
            return
        raw = state.read(STORE_KEY, None)
        if isinstance(raw, list):
            _workflows.clear()
            for row in raw[:MAX_WORKFLOWS]:
                if isinstance(row, dict):
                    _workflows.append(row)
    except Exception as exc:  # noqa: BLE001
        import logging
        logging.getLogger(__name__).debug("Failed to load workflows: %s", exc)


def validate_condition(node: Any, depth: int = 0) -> dict[str, Any]:
    """Validate a composable condition DAG node (all | any | not | leaf)."""
    if depth > MAX_DEPTH:
        raise ValueError("Condition nesting exceeds maximum depth")
    if not isinstance(node, dict):
        raise TypeError("Condition must be an object")

    for comb in ("all", "any"):
        if comb in node:
            items = node[comb]
            if not isinstance(items, list) or not items or len(items) > 16:
                raise ValueError(f"{comb} must contain 1..16 child conditions")
            return {comb: [validate_condition(child, depth + 1) for child in items]}
    if "not" in node:
        return {"not": validate_condition(node["not"], depth + 1)}

    field = str(node.get("field") or "").strip().lower()
    if field not in FIELDS:
        raise ValueError(f"Unsupported condition field: {field!r}")
    op = str(node.get("op") or "==").strip().lower()
    if op not in (*OPS.keys(), "in", "contains", "matches"):
        raise ValueError(f"Unsupported condition operator: {op!r}")
    value = node.get("value")
    if field == "name_regex":
        if not isinstance(value, str) or not value or len(value) > 256:
            raise ValueError("name_regex requires a non-empty pattern <= 256 chars")
        compile_safe_regex(value, re.IGNORECASE, max_len=256)
        op = "matches"
    return {"field": field, "op": op, "value": value}


def validate_action(action: Any) -> dict[str, Any]:
    if not isinstance(action, dict):
        raise TypeError("Action must be an object")
    kind = str(action.get("type") or "").strip().lower()
    if kind not in ACTIONS:
        raise ValueError(f"Unsupported action type: {kind!r}")
    params = action.get("params") if isinstance(action.get("params"), dict) else {}
    return {"type": kind, "params": dict(params)}


def validate_workflow(raw: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise TypeError("Workflow must be an object")
    wid = str(raw.get("id") or "").strip()
    if not re.fullmatch(r"[a-zA-Z0-9_.-]{1,48}", wid):
        raise ValueError("Workflow id must match [a-zA-Z0-9_.-]{1,48}")
    name = str(raw.get("name") or wid).strip()[:80]
    trigger = str(raw.get("trigger") or "on_enqueue").strip().lower()
    if trigger not in TRIGGERS:
        raise ValueError(f"Unsupported trigger: {trigger!r}")
    enabled = bool(raw.get("enabled", True))
    priority = int(raw.get("priority", 100))
    condition = validate_condition(raw.get("condition") or {})
    actions_raw = raw.get("actions")
    if not isinstance(actions_raw, list) or not actions_raw or len(actions_raw) > 8:
        raise ValueError("Workflow requires 1..8 actions")
    actions = [validate_action(a) for a in actions_raw]
    stop_on_match = bool(raw.get("stop_on_match", False))
    return {
        "id": wid,
        "name": name,
        "trigger": trigger,
        "enabled": enabled,
        "priority": priority,
        "stop_on_match": stop_on_match,
        "condition": condition,
        "actions": actions,
        "updated_at": round(float(raw.get("updated_at") or time.time()), 1),
    }


def _extract_item_field(item: dict[str, Any], field: str) -> Any:
    if field == "size_mb":
        if item.get("size_mb") is not None:
            return float(item["size_mb"])
        sb = item.get("size_bytes") or item.get("input_bytes") or 0
        return float(sb) / 1_048_576.0
    if field == "height":
        return int(item.get("height") or 0)
    if field == "hdr":
        return bool(item.get("hdr") or item.get("is_hdr"))
    if field == "codec":
        return str(item.get("codec") or item.get("vcodec") or "").strip().lower()
    if field == "duration_sec":
        return float(item.get("duration_sec") or item.get("media_seconds") or 0.0)
    if field == "languages":
        langs = item.get("languages") or []
        if isinstance(langs, str):
            return [x.strip().lower() for x in langs.split(",") if x.strip()]
        return [str(x).strip().lower() for x in langs]
    if field == "content_class":
        return str(item.get("content_class") or item.get("category") or "general").strip().lower()
    if field == "nsfw":
        return bool(item.get("nsfw") or str(item.get("category") or "").lower() == "nsfw")
    if field == "predicted_savings_pct":
        val = item.get("predicted_savings_pct")
        if val is None:
            val = item.get("saved_pct")
        return float(val) if val is not None else 0.0
    if field == "window":
        return str(item.get("window") or "day").strip().lower()
    if field == "name_regex":
        return str(item.get("name") or "")
    return None


def eval_condition(node: dict[str, Any], item: dict[str, Any]) -> bool:
    if "all" in node:
        return all(eval_condition(child, item) for child in node["all"])
    if "any" in node:
        return any(eval_condition(child, item) for child in node["any"])
    if "not" in node:
        return not eval_condition(node["not"], item)

    field = node["field"]
    op = node["op"]
    expected = node["value"]
    actual = _extract_item_field(item, field)

    if op == "matches":
        pat = compile_safe_regex(str(expected), re.IGNORECASE, max_len=256)
        return bool(pat.search(str(actual or "")))
    if op == "contains":
        exp_low = str(expected or "").strip().lower()
        if isinstance(actual, list):
            return exp_low in actual
        return exp_low in str(actual or "").lower()
    if op == "in":
        vals = expected if isinstance(expected, (list, tuple, set)) else [expected]
        norm_vals = [str(v).strip().lower() if isinstance(actual, str) else v for v in vals]
        return actual in norm_vals
    fn = OPS.get(op)
    if fn is None:
        return False
    try:
        if isinstance(actual, bool):
            return bool(fn(actual, bool(expected)))
        if isinstance(actual, (int, float)):
            return bool(fn(float(actual), float(expected)))
        return bool(fn(str(actual).lower(), str(expected).lower()))
    except (TypeError, ValueError):
        return False


def import_legacy_autorules(rules: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """Convert legacy autorule_utils records into equivalent DAG workflow dicts (read-only)."""
    if rules is None:
        try:
            rules = list(autorule_utils.load_autorules() or [])
        except Exception:  # noqa: BLE001
            rules = []
    converted: list[dict[str, Any]] = []
    for idx, rule in enumerate(rules, start=1):
        if not isinstance(rule, dict):
            continue
        clauses: list[dict[str, Any]] = []
        if rule.get("pattern") or rule.get("regex"):
            pat = str(rule.get("pattern") or rule.get("regex"))
            clauses.append({"field": "name_regex", "op": "matches", "value": pat})
        if rule.get("min_height"):
            clauses.append({"field": "height", "op": ">=", "value": int(rule["min_height"])})
        if rule.get("min_size_bytes"):
            clauses.append({"field": "size_mb", "op": ">=", "value": round(float(rule["min_size_bytes"]) / 1_048_576.0, 1)})
        if rule.get("codec"):
            clauses.append({"field": "codec", "op": "==", "value": str(rule["codec"]).lower()})
        if not clauses:
            clauses.append({"field": "size_mb", "op": ">=", "value": 0})
        actions: list[dict[str, Any]] = []
        if rule.get("preset"):
            actions.append({"type": "select_preset", "params": {"preset": str(rule["preset"])}})
        if rule.get("priority") is not None:
            actions.append({"type": "set_priority", "params": {"priority": rule["priority"]}})
        if rule.get("target_size"):
            actions.append({"type": "set_target_size", "params": {"target_size": str(rule["target_size"])}})
        if not actions:
            actions.append({"type": "adaptive_per_title", "params": {"mode": "recommend"}})
        converted.append(
            {
                "id": f"legacy-{idx}",
                "name": str(rule.get("name") or f"Legacy Rule {idx}")[:80],
                "trigger": "on_enqueue",
                "enabled": bool(rule.get("enabled", True)),
                "priority": 100 + idx,
                "stop_on_match": True,
                "condition": {"all": clauses} if len(clauses) > 1 else clauses[0],
                "actions": actions,
                "legacy": True,
            }
        )
    return converted


def dry_run(
    rules: list[dict[str, Any]],
    items: list[dict[str, Any]],
    *,
    trigger: str | None = None,
) -> dict[str, Any]:
    """Simulate DAG rules against Queue/History items with zero side effects."""
    ordered = sorted(
        (r for r in rules if r.get("enabled", True) and (trigger is None or r.get("trigger") == trigger)),
        key=lambda r: int(r.get("priority", 100)),
    )
    matches: list[dict[str, Any]] = []
    for item in items:
        matched_ids: list[str] = []
        planned_actions: list[dict[str, Any]] = []
        for rule in ordered:
            try:
                hit = eval_condition(rule["condition"], item)
            except (ValueError, KeyError):
                hit = False
            if hit:
                matched_ids.append(rule["id"])
                planned_actions.extend(rule.get("actions") or [])
                if rule.get("stop_on_match"):
                    break
        if matched_ids:
            matches.append(
                {
                    "id": item.get("id") or item.get("history_id") or "",
                    "name": str(item.get("name") or "media")[:160],
                    "matched_workflows": matched_ids,
                    "planned_actions": planned_actions,
                }
            )
    return {
        "total_items": len(items),
        "matched_count": len(matches),
        "matches": matches[:200],
    }


def list_workflows(*, include_legacy: bool = True) -> list[dict[str, Any]]:
    with _lock:
        _ensure_loaded_locked()
        rows = [dict(r) for r in _workflows]
    if include_legacy:
        rows.extend(import_legacy_autorules())
    return rows


def save_workflow(raw: dict[str, Any]) -> dict[str, Any]:
    wf = validate_workflow(raw)
    with _lock:
        _ensure_loaded_locked()
        updated = [r for r in _workflows if r.get("id") != wf["id"]]
        if len(updated) >= MAX_WORKFLOWS:
            raise ValueError(f"Maximum {MAX_WORKFLOWS} workflows reached")
        updated.append(wf)
        updated.sort(key=lambda r: int(r.get("priority", 100)))
        if local_db_utils._commit(**{STORE_KEY: updated}) is False:
            raise RuntimeError("Workflow storage unavailable")
        _workflows.clear()
        _workflows.extend(updated)
    return wf


def delete_workflow(workflow_id: str) -> bool:
    wid = str(workflow_id or "").strip()
    with _lock:
        _ensure_loaded_locked()
        updated = [r for r in _workflows if r.get("id") != wid]
        if len(updated) == len(_workflows):
            return False
        if local_db_utils._commit(**{STORE_KEY: updated}) is False:
            raise RuntimeError("Workflow storage unavailable")
        _workflows.clear()
        _workflows.extend(updated)
    return True


def snapshot() -> dict[str, Any]:
    return {
        "enabled": is_enabled(),
        "triggers": list(TRIGGERS),
        "fields": list(FIELDS),
        "actions": list(ACTIONS),
        "items": list_workflows(include_legacy=True),
    }
