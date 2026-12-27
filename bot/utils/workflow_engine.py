"""Composable Trigger -> Condition -> Action DAG workflow engine (backward-compatible with autorules)."""

from __future__ import annotations

import math
import operator
import re
import threading
import time
from copy import deepcopy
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
MAX_DRY_RUN_ITEMS = 500
MAX_PAYLOAD_KEYS = 48
MAX_PAYLOAD_DEPTH = 3
MAX_PAYLOAD_LIST_LEN = 64
MAX_PAYLOAD_STR_LEN = 1024

_lock = threading.RLock()
_commit_lock = threading.Lock()
_workflows: list[dict[str, Any]] = []
_loaded = False


def is_enabled(state: Any = None) -> bool:
    from bot.utils.intel_settings import get_runtime_media_setting

    return bool(get_runtime_media_setting("workflow_engine_enabled", False, state))


def reset_memory(*, clear_loaded: bool = True) -> None:
    global _loaded
    with _lock:
        _workflows.clear()
        if clear_loaded:
            _loaded = False


def _ensure_loaded_locked() -> bool:
    global _loaded
    if _loaded:
        return True
    try:
        from bot.utils.media_report_store import read_media_store

        configured, raw = read_media_store(STORE_KEY, None)
        if not configured:
            # In-memory-only mode; retry hydration if a backend appears later.
            return True
        if raw is not None and not isinstance(raw, list):
            raise ValueError("Invalid stored media collection")
        if isinstance(raw, list):
            _workflows.clear()
            for row in raw[:MAX_WORKFLOWS]:
                if isinstance(row, dict):
                    _workflows.append(row)
        _loaded = True
        return True
    except Exception as exc:  # noqa: BLE001
        import logging
        logging.getLogger(__name__).debug("Failed to load workflows: %s", exc)
        return False


def _validate_bounded_value(val: Any, *, depth: int = 0) -> Any:
    """Validate bounded JSON-compatible scalars/containers (finite numbers, bounded depth/size)."""
    if depth > MAX_PAYLOAD_DEPTH:
        raise ValueError("Payload nesting exceeds maximum depth")
    if val is None or isinstance(val, bool):
        return val
    if isinstance(val, int):
        if abs(val) > 10**15:
            raise ValueError("Numeric value out of range")
        return val
    if isinstance(val, float):
        if not math.isfinite(val) or abs(val) > 1e15:
            raise ValueError("Numeric value must be finite")
        return val
    if isinstance(val, str):
        if len(val) > MAX_PAYLOAD_STR_LEN:
            raise ValueError("String value exceeds maximum length")
        return val
    if isinstance(val, list):
        if len(val) > MAX_PAYLOAD_LIST_LEN:
            raise ValueError("List value exceeds maximum length")
        return [_validate_bounded_value(item, depth=depth + 1) for item in val]
    if isinstance(val, dict):
        if len(val) > MAX_PAYLOAD_KEYS:
            raise ValueError("Object exceeds maximum key count")
        cleaned: dict[str, Any] = {}
        for k, v in val.items():
            if not isinstance(k, str) or not k or len(k) > 64:
                raise ValueError("Object keys must be 1..64 char strings")
            cleaned[k] = _validate_bounded_value(v, depth=depth + 1)
        return cleaned
    raise ValueError(f"Unsupported value type: {type(val).__name__}")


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
    value = _validate_bounded_value(node.get("value"), depth=1)
    if field == "name_regex" or op == "matches":
        if not isinstance(value, str) or not value or len(value) > 256:
            raise ValueError("Regex pattern requires a non-empty string <= 256 chars")
        compile_safe_regex(value, re.IGNORECASE, max_len=256)
        op = "matches"
    return {"field": field, "op": op, "value": value}


def validate_action(action: Any) -> dict[str, Any]:
    if not isinstance(action, dict):
        raise TypeError("Action must be an object")
    kind = str(action.get("type") or "").strip().lower()
    if kind not in ACTIONS:
        raise ValueError(f"Unsupported action type: {kind!r}")
    raw_params = action.get("params")
    if raw_params is None:
        params: dict[str, Any] = {}
    elif isinstance(raw_params, dict):
        params = _validate_bounded_value(raw_params, depth=0)
    else:
        raise ValueError("Action params must be an object")
    return {"type": kind, "params": params}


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
    raw_pri = raw.get("priority", 100)
    if isinstance(raw_pri, bool) or not isinstance(raw_pri, (int, float)) or not math.isfinite(float(raw_pri)):
        raise ValueError("Workflow priority must be a finite integer")
    priority = int(raw_pri)
    if not (-10000 <= priority <= 10000):
        raise ValueError("Workflow priority must be between -10000 and 10000")
    condition = validate_condition(raw.get("condition") or {})
    actions_raw = raw.get("actions")
    if not isinstance(actions_raw, list) or not actions_raw or len(actions_raw) > 8:
        raise ValueError("Workflow requires 1..8 actions")
    actions = [validate_action(a) for a in actions_raw]
    stop_on_match = bool(raw.get("stop_on_match", False))
    raw_updated = raw.get("updated_at")
    if raw_updated is not None:
        if isinstance(raw_updated, bool) or not isinstance(raw_updated, (int, float)) or not math.isfinite(float(raw_updated)):
            raise ValueError("updated_at must be a finite number")
        updated_at = round(float(raw_updated), 1)
    else:
        updated_at = round(time.time(), 1)
    return {
        "id": wid,
        "name": name,
        "trigger": trigger,
        "enabled": enabled,
        "priority": priority,
        "stop_on_match": stop_on_match,
        "condition": condition,
        "actions": actions,
        "updated_at": updated_at,
    }


def validate_dry_run_rules(rules: Any) -> list[dict[str, Any]]:
    """Validate an ad-hoc list of workflow rules passed to /api/workflows/dry_run."""
    if not isinstance(rules, list):
        raise ValueError("rules must be a list of workflow objects")
    if len(rules) > MAX_WORKFLOWS:
        raise ValueError(f"rules exceeds maximum of {MAX_WORKFLOWS} workflows")
    return [validate_workflow(rule) for rule in rules]


def validate_dry_run_items(items: Any) -> list[dict[str, Any]]:
    """Validate an ad-hoc list of candidate items passed to /api/workflows/dry_run."""
    if not isinstance(items, list):
        raise ValueError("items must be a list of objects")
    if len(items) > MAX_DRY_RUN_ITEMS:
        raise ValueError(f"items exceeds maximum of {MAX_DRY_RUN_ITEMS} entries")
    cleaned: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("Each dry_run item must be an object")
        cleaned.append(_validate_bounded_value(item, depth=0))
    return cleaned


def _finite_metadata_number(value: Any, *, integer: bool = False) -> float | int:
    if value is None:
        return 0
    if isinstance(value, bool):
        raise ValueError("Boolean is not a media measurement")
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("Invalid media measurement") from exc
    if not math.isfinite(number) or (integer and not number.is_integer()):
        raise ValueError("Invalid media measurement")
    return int(number) if integer else number


def _metadata_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in ("true", "on", "1"):
            return True
        if normalized in ("false", "off", "0"):
            return False
    if type(value) is int and value in (0, 1):
        return bool(value)
    raise ValueError("Invalid boolean media metadata")


def _first_known(item: dict[str, Any], *fields: str):
    return next((item[key] for key in fields if item.get(key) is not None), None)


def _extract_item_field(item: dict[str, Any], field: str) -> Any:
    if field == "size_mb":
        if item.get("size_mb") is not None:
            return _finite_metadata_number(item["size_mb"])
        sb = _first_known(item, "size_bytes", "input_bytes")
        return _finite_metadata_number(sb) / 1_048_576.0
    if field == "height":
        return _finite_metadata_number(item.get("height"), integer=True)
    if field == "hdr":
        return _metadata_bool(_first_known(item, "hdr", "is_hdr"))
    if field == "codec":
        return str(item.get("codec") or item.get("vcodec") or "").strip().lower()
    if field == "duration_sec":
        return _finite_metadata_number(_first_known(item, "duration_sec", "media_seconds"))
    if field == "languages":
        langs = item.get("languages")
        if langs is None:
            return []
        if isinstance(langs, str):
            return [x.strip().lower() for x in langs.split(",") if x.strip()]
        if not isinstance(langs, (list, tuple)) or any(not isinstance(x, str) for x in langs):
            # Invalid metadata must not match a language condition or stop
            # unrelated candidates in a batch. dry_run handles ValueError.
            raise ValueError("languages must be text or a sequence of language codes")
        return [x.strip().lower() for x in langs if x.strip()]
    if field == "content_class":
        return str(item.get("content_class") or item.get("category") or "general").strip().lower()
    if field == "nsfw":
        return _metadata_bool(item["nsfw"]) if item.get("nsfw") is not None else str(item.get("category") or "").lower() == "nsfw"
    if field == "predicted_savings_pct":
        val = item.get("predicted_savings_pct")
        if val is None:
            val = item.get("saved_pct")
        return _finite_metadata_number(val)
    if field == "window":
        return str(item.get("window") or "day").strip().lower()
    if field == "name_regex":
        return str(item.get("name") or "")
    return None


def _legacy_workflow_matches(matchers: dict[str, Any], item: dict[str, Any]) -> bool:
    """Simulate original autorule conditions without changing the saved rule."""
    if not isinstance(matchers, dict) or any(
        key not in autorule_utils._VALID_MATCHER_KEYS for key in matchers
    ):
        return False
    ctx = dict(item)
    aliases = {
        "filename": ("name",),
        "chat_id": ("source_chat_id", "source_chat"),
        "forward_from_chat_id": ("forward_from_chat",),
        "size_bytes": ("input_bytes",),
        "duration": ("duration_sec", "media_seconds"),
        "vcodec": ("codec",),
        "category": ("content_class",),
        "hdr": ("is_hdr",),
        "alangs": ("audio_languages",),
        "slangs": ("subtitle_languages",),
    }
    for key, candidates in aliases.items():
        if ctx.get(key) is None:
            ctx[key] = next((ctx.get(alias) for alias in candidates if ctx.get(alias) is not None), None)
    if ctx.get("size_bytes") is None and ctx.get("size_mb") is not None:
        try:
            ctx["size_bytes"] = round(float(ctx["size_mb"]) * 1_048_576)
        except (TypeError, ValueError, OverflowError):
            return False

    # Only use actual per-track metadata. A combined language list cannot
    # prove a subtitle match and an audio match separately.
    if isinstance(item.get("audio_streams"), list) or isinstance(item.get("subtitle_streams"), list):
        try:
            fields = autorule_utils.extract_profile_autorule_fields(item)
            if isinstance(item.get("audio_streams"), list):
                for key in ("acodecs", "channels_list", "alangs"):
                    if ctx.get(key) is None:
                        ctx[key] = fields[key]
            if isinstance(item.get("subtitle_streams"), list) and ctx.get("slangs") is None:
                ctx["slangs"] = fields["slangs"]
        except (TypeError, ValueError, KeyError, OverflowError):
            return False
    try:
        if not autorule_utils._matches_enqueue_conditions(matchers, ctx):
            return False
        matches, _missing = autorule_utils._matches_probe_conditions(matchers, ctx)
        return matches
    except (TypeError, ValueError, KeyError, OverflowError):
        return False


def eval_condition(node: dict[str, Any], item: dict[str, Any]) -> bool:
    if "legacy_matchers" in node:
        return _legacy_workflow_matches(node["legacy_matchers"], item)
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
        norm_vals = [
            _metadata_bool(v) if isinstance(actual, bool) else
            str(v).strip().lower() if isinstance(actual, str) else v
            for v in vals
        ]
        return actual in norm_vals
    fn = OPS.get(op)
    if fn is None:
        return False
    try:
        if isinstance(actual, bool):
            return bool(fn(actual, _metadata_bool(expected)))
        if isinstance(actual, (int, float)):
            return bool(fn(float(actual), float(expected)))
        return bool(fn(str(actual).lower(), str(expected).lower()))
    except (TypeError, ValueError):
        return False


def _legacy_action_preview(raw_actions: dict[str, Any]) -> list[dict[str, Any]]:
    actions: list[dict[str, Any]] = []
    if raw_actions.get("preset"):
        actions.append({"type": "select_preset", "params": {"preset": str(raw_actions["preset"])}})
    if raw_actions.get("pri") is not None:
        actions.append({"type": "set_priority", "params": {"priority": raw_actions["pri"]}})
    if raw_actions.get("target"):
        actions.append({"type": "set_target_size", "params": {"target_size": str(raw_actions["target"])}})
    pp_params: dict[str, Any] = {}
    if raw_actions.get("tonemap"):
        pp_params["hdr_mode"] = str(raw_actions["tonemap"])
    if "autocrop" in raw_actions:
        pp_params["autocrop"] = bool(raw_actions["autocrop"])
    if "norm" in raw_actions:
        pp_params["norm"] = raw_actions["norm"]
    if pp_params:
        actions.append({"type": "enable_preprocess", "params": pp_params})
    if "wm" in raw_actions:
        actions.append({"type": "watermark", "params": {"enabled": bool(raw_actions["wm"])}})

    return actions


def import_legacy_autorules(rules: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """Convert legacy autorule_utils records (nested matchers/actions or flat dicts) into DAG workflows."""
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
        actions: list[dict[str, Any]] = []

        matchers = rule.get("matchers") if isinstance(rule.get("matchers"), dict) else None
        raw_actions = rule.get("actions") if isinstance(rule.get("actions"), dict) else None

        if matchers is not None:
            # The existing legacy evaluator knows all of the legacy matcher
            # semantics, including distinct audio and subtitle language groups.
            # Keep the whole matcher set rather than projecting it into an
            # incomplete DAG that might broaden a narrow rule into a wildcard.
            clauses.append({"legacy_matchers": deepcopy(matchers)})

        # Backward compatibility for flat legacy dicts
        if rule.get("pattern") or rule.get("regex"):
            pat = str(rule.get("pattern") or rule.get("regex"))
            clauses.append({"field": "name_regex", "op": "matches", "value": pat})
        if rule.get("min_height"):
            clauses.append({"field": "height", "op": ">=", "value": int(rule["min_height"])})
        if rule.get("min_size_bytes"):
            clauses.append(
                {
                    "field": "size_mb",
                    "op": ">=",
                    "value": round(float(rule["min_size_bytes"]) / 1_048_576.0, 1),
                }
            )
        if rule.get("codec"):
            clauses.append({"field": "codec", "op": "==", "value": str(rule["codec"]).lower()})
        if not clauses:
            clauses.append({"field": "size_mb", "op": ">=", "value": 0})

        if raw_actions is not None:
            actions.extend(_legacy_action_preview(raw_actions))

        # Flat legacy action keys
        if rule.get("preset"):
            actions.append({"type": "select_preset", "params": {"preset": str(rule["preset"])}})
        if rule.get("priority") is not None:
            actions.append({"type": "set_priority", "params": {"priority": rule["priority"]}})
        if rule.get("target_size"):
            actions.append({"type": "set_target_size", "params": {"target_size": str(rule["target_size"])}})
        if not actions and raw_actions is None:
            actions.append({"type": "adaptive_per_title", "params": {"mode": "recommend"}})

        is_probe_rule = bool(matchers is not None and autorule_utils.rule_has_probe_matchers(rule))
        converted.append(
            {
                "id": f"legacy-{idx}",
                "name": str(rule.get("name") or rule.get("raw") or f"Legacy Rule {idx}")[:80],
                "trigger": "on_probe" if is_probe_rule else "on_enqueue",
                "enabled": bool(rule.get("enabled", True)),
                "priority": 100 + idx,
                "stop_on_match": True,
                "condition": {"all": clauses} if len(clauses) > 1 else clauses[0],
                "actions": actions,
                "legacy": True,
                **({"legacy_actions": deepcopy(raw_actions)} if raw_actions is not None else {}),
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
    matched_count = 0
    native_rules = [rule for rule in ordered if not isinstance(rule.get("legacy_actions"), dict)]
    legacy_rules = [rule for rule in ordered if isinstance(rule.get("legacy_actions"), dict)]
    for item in items:
        matched_ids: list[str] = []
        planned_actions: list[dict[str, Any]] = []
        legacy_actions: dict[str, Any] = {}
        raw_explicit = item.get("explicit_fields")
        explicit = {str(field).strip().lower() for field in raw_explicit} if isinstance(raw_explicit, (list, tuple, set)) else set()
        for rule in native_rules:
            try:
                hit = eval_condition(rule["condition"], item)
            except (ValueError, TypeError, KeyError, OverflowError):
                hit = False
            if hit:
                matched_ids.append(rule["id"])
                planned_actions.extend(rule.get("actions") or [])
                if rule.get("stop_on_match"):
                    break
        # Legacy autorules still evaluate independently after the Media OS DAG.
        # Earlier matches win per original action field, not per entire rule.
        for rule in legacy_rules:
            try:
                hit = eval_condition(rule["condition"], item)
            except (ValueError, TypeError, KeyError, OverflowError):
                hit = False
            if hit:
                matched_ids.append(rule["id"])
                for field, value in rule["legacy_actions"].items():
                    if field not in explicit:
                        legacy_actions.setdefault(field, value)
        if legacy_actions:
            planned_actions.extend(_legacy_action_preview(legacy_actions))
        if matched_ids:
            matched_count += 1
            if len(matches) >= 200:
                # The report only exposes the first 200 results, but every
                # item's native and legacy rules still evaluate for the count.
                continue
            result = {
                "id": item.get("id") or item.get("history_id") or "",
                "name": str(item.get("name") or "media")[:160],
                "matched_workflows": matched_ids,
                "planned_actions": planned_actions,
            }
            if legacy_actions:
                # Keep equivalent original actions visible even when they have
                # no Media OS action type; this is a read-only simulator.
                result["legacy_planned_actions"] = legacy_actions
            matches.append(result)
    return {
        "total_items": len(items),
        "matched_count": matched_count,
        "matches": matches,
    }


def list_workflows(*, include_legacy: bool = True) -> list[dict[str, Any]]:
    with _lock:
        if not _ensure_loaded_locked():
            raise RuntimeError("Workflow storage could not be loaded")
        rows = deepcopy(_workflows)
    if include_legacy:
        rows.extend(import_legacy_autorules())
    return rows


def save_workflow(raw: dict[str, Any]) -> dict[str, Any]:
    wf = validate_workflow(raw)
    with _commit_lock:
        with _lock:
            if not _ensure_loaded_locked():
                raise RuntimeError("Workflow storage could not be loaded")
            updated = [r for r in _workflows if r.get("id") != wf["id"]]
            if len(updated) >= MAX_WORKFLOWS:
                raise ValueError(f"Maximum {MAX_WORKFLOWS} workflows reached")
            updated.append(wf)
            updated.sort(key=lambda r: int(r.get("priority", 100)))
        if local_db_utils._commit(**{STORE_KEY: updated}) is False:
            raise RuntimeError("Workflow storage unavailable")
        with _lock:
            _workflows.clear()
            _workflows.extend(updated)
    return wf


def delete_workflow(workflow_id: str) -> bool:
    wid = str(workflow_id or "").strip()
    with _commit_lock:
        with _lock:
            if not _ensure_loaded_locked():
                raise RuntimeError("Workflow storage could not be loaded")
            updated = [r for r in _workflows if r.get("id") != wid]
            if len(updated) == len(_workflows):
                return False
        if local_db_utils._commit(**{STORE_KEY: updated}) is False:
            raise RuntimeError("Workflow storage unavailable")
        with _lock:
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
