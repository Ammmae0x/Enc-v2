"""Stage-checkpointed job journal (`.job_journal.json`) for crash/restart resume recovery."""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from typing import Any, Iterable, Optional

from bot import LOGS
from bot.utils.bot_utils import atomic_write_text

JOURNAL_FILE = ".job_journal.json"
_journal_lock = threading.Lock()

STAGE_ORDER = {
    "DOWNLOADED": 1,
    "ENCODED": 2,
    "MUXED": 3,
    "UPLOADED_TG": 4,
    "UPLOADED_TURBO": 4,
}


def serialize_queue_id(queue_id: Any) -> str:
    if isinstance(queue_id, (tuple, list)) and len(queue_id) == 2:
        return f"{queue_id[0]}:{queue_id[1]}"
    return str(queue_id or "")


def make_template_hash(template_text: Any) -> str:
    raw = str(template_text or "").strip().encode("utf-8", errors="ignore")
    return hashlib.sha256(raw).hexdigest()[:12]


def _stat_file(path: Optional[str]) -> Optional[tuple[str, int, int]]:
    if not path or not os.path.isfile(path):
        return None
    try:
        st = os.stat(path)
        if st.st_size <= 0:
            return None
        return (str(path), int(st.st_size), int(st.st_mtime_ns))
    except OSError:
        return None


def _read_journal(path: Optional[str] = None) -> dict[str, dict[str, Any]]:
    store = JOURNAL_FILE if path is None else path
    if not store or not os.path.isfile(store):
        return {}
    try:
        with open(store, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
        if isinstance(raw, dict):
            return {str(k): v for k, v in raw.items() if isinstance(v, dict)}
    except Exception as exc:
        LOGS.warning(f"[journal] Failed reading {store}: {exc}")
    return {}


def _write_journal(data: dict[str, dict[str, Any]], path: Optional[str] = None) -> None:
    store = JOURNAL_FILE if path is None else path
    if not store:
        return
    if not data:
        if os.path.isfile(store):
            try:
                os.remove(store)
            except OSError:
                pass
        return
    atomic_write_text(store, json.dumps(data, indent=2, sort_keys=True) + "\n")


def _identity_mismatches(
    entry: dict[str, Any],
    *,
    batch_select: Optional[int] = None,
    source_name: Optional[str] = None,
) -> bool:
    entry_sel = entry.get("batch_select")
    if batch_select is not None and entry_sel is not None:
        try:
            if int(entry_sel) != int(batch_select):
                return True
        except (TypeError, ValueError):
            return True
    entry_src = entry.get("source_name")
    if source_name and entry_src and str(entry_src) != str(source_name):
        return True
    return False


def record_checkpoint(
    queue_id: Any,
    stage: str,
    *,
    pass_index: int = 0,
    dl_path: Optional[str] = None,
    out_path: Optional[str] = None,
    template_hash: Optional[str] = None,
    uploaded_target: Optional[str] = None,
    batch_select: Optional[int] = None,
    source_name: Optional[str] = None,
    completed_passes: Optional[Iterable[int]] = None,
    extra: Optional[dict[str, Any]] = None,
    path: Optional[str] = None,
) -> dict[str, Any]:
    """Persist an atomic stage checkpoint for `queue_id` with exact file size & mtime_ns."""
    key = serialize_queue_id(queue_id)
    if not key:
        return {}

    with _journal_lock:
        data = _read_journal(path)
        entry = dict(data.get(key) or {})
        if _identity_mismatches(entry, batch_select=batch_select, source_name=source_name):
            entry = {}
        prev_pass = entry.get("pass_index")
        norm_stage = str(stage).upper()
        if (prev_pass is not None and int(prev_pass) != int(pass_index)) or norm_stage == "DOWNLOADED":
            for stale_k in ("out_path", "out_size", "out_mtime_ns", "uploaded_targets"):
                entry.pop(stale_k, None)
        entry["queue_id"] = key
        entry["stage"] = norm_stage
        entry["pass_index"] = int(pass_index)
        if batch_select is not None:
            entry["batch_select"] = int(batch_select)
        if source_name:
            entry["source_name"] = str(source_name)
        if completed_passes is not None:
            prev_cp = entry.get("completed_passes")
            merged: set[int] = set()
            for item in (prev_cp if isinstance(prev_cp, list) else []):
                try:
                    merged.add(int(item))
                except (TypeError, ValueError):
                    pass
            for item in completed_passes:
                try:
                    val = int(item)
                    if val >= 0:
                        merged.add(val)
                except (TypeError, ValueError):
                    pass
            entry["completed_passes"] = sorted(merged)
        if template_hash:
            entry["template_hash"] = str(template_hash)
        if dl_path:
            dl_stat = _stat_file(dl_path)
            if dl_stat:
                entry["dl_path"], entry["dl_size"], entry["dl_mtime_ns"] = dl_stat
        if out_path:
            out_stat = _stat_file(out_path)
            if out_stat:
                entry["out_path"], entry["out_size"], entry["out_mtime_ns"] = out_stat
        if uploaded_target:
            tgt_norm = str(uploaded_target).strip().lower()
            prev_tgts = entry.get("uploaded_targets")
            tgts = list(prev_tgts) if isinstance(prev_tgts, list) else []
            if tgt_norm and tgt_norm not in tgts:
                tgts.append(tgt_norm)
            entry["uploaded_targets"] = tgts
        if extra:
            entry.update(extra)
        entry["updated_at"] = time.time()
        data[key] = entry
        _write_journal(data, path)
        return dict(entry)


def _matches_stat(entry: dict[str, Any], prefix: str) -> bool:
    fpath = entry.get(f"{prefix}_path")
    exp_size = entry.get(f"{prefix}_size")
    exp_mtime = entry.get(f"{prefix}_mtime_ns")
    if not fpath or not exp_size or not os.path.isfile(fpath):
        return False
    try:
        st = os.stat(fpath)
        if int(st.st_size) != int(exp_size) or int(st.st_size) <= 0:
            return False
        if exp_mtime is not None and int(st.st_mtime_ns) != int(exp_mtime):
            return False
        return True
    except (OSError, TypeError, ValueError):
        return False


def load_valid_checkpoint(
    queue_id: Any,
    *,
    pass_index: int = 0,
    template_hash: Optional[str] = None,
    batch_select: Optional[int] = None,
    source_name: Optional[str] = None,
    path: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    """Return validated checkpoint for `queue_id` if referenced files still exist untouched."""
    key = serialize_queue_id(queue_id)
    if not key:
        return None
    with _journal_lock:
        entry = _read_journal(path).get(key)
    if not isinstance(entry, dict):
        return None
    if _identity_mismatches(entry, batch_select=batch_select, source_name=source_name):
        return None

    stage = str(entry.get("stage") or "").upper()
    dl_ok = _matches_stat(entry, "dl")
    out_ok = _matches_stat(entry, "out")
    tpl_ok = (not template_hash) or (not entry.get("template_hash")) or (entry.get("template_hash") == template_hash)

    def _downgrade_downloaded() -> dict[str, Any]:
        downgraded = dict(entry)
        downgraded["stage"] = "DOWNLOADED"
        downgraded["pass_index"] = int(pass_index)
        for stale_k in ("out_path", "out_size", "out_mtime_ns", "uploaded_targets", "dl_missing"):
            downgraded.pop(stale_k, None)
        return downgraded

    if int(entry.get("pass_index", 0)) != int(pass_index):
        if dl_ok and stage in ("DOWNLOADED", "PASS_DONE", "ENCODED", "MUXED", "UPLOADED_TG", "UPLOADED_TURBO"):
            return _downgrade_downloaded()
        return None

    if stage in ("ENCODED", "MUXED", "UPLOADED_TG", "UPLOADED_TURBO"):
        if out_ok and tpl_ok:
            res = dict(entry)
            if not dl_ok:
                res["dl_missing"] = True
            return res
        # If template changed or output missing, gracefully downgrade to DOWNLOADED if dl still valid
        if dl_ok:
            return _downgrade_downloaded()
        return None

    if stage == "DOWNLOADED" and dl_ok:
        return dict(entry)
    return None


def get_completed_passes(
    queue_id: Any,
    *,
    batch_select: Optional[int] = None,
    source_name: Optional[str] = None,
    path: Optional[str] = None,
) -> list[int]:
    """Return persisted completed 0-based pass indices matching this job/batch-item."""
    key = serialize_queue_id(queue_id)
    if not key:
        return []
    with _journal_lock:
        entry = _read_journal(path).get(key)
    if not isinstance(entry, dict):
        return []
    if _identity_mismatches(entry, batch_select=batch_select, source_name=source_name):
        return []
    raw_cp = entry.get("completed_passes")
    if not isinstance(raw_cp, list):
        return []
    out: list[int] = []
    for item in raw_cp:
        try:
            idx = int(item)
            if idx >= 0 and idx not in out:
                out.append(idx)
        except (TypeError, ValueError):
            pass
    return sorted(out)


def clear_checkpoint(queue_id: Any, *, path: Optional[str] = None) -> bool:
    key = serialize_queue_id(queue_id)
    if not key:
        return False
    with _journal_lock:
        data = _read_journal(path)
        if key not in data:
            return False
        data.pop(key, None)
        _write_journal(data, path)
    return True


def prune_orphaned_checkpoints(valid_queue_ids: Iterable[Any], *, path: Optional[str] = None) -> int:
    valid_keys = {serialize_queue_id(q) for q in valid_queue_ids}
    removed = 0
    with _journal_lock:
        data = _read_journal(path)
        keep: dict[str, dict[str, Any]] = {}
        for k, entry in data.items():
            if k in valid_keys and (_matches_stat(entry, "dl") or _matches_stat(entry, "out")):
                keep[k] = entry
            else:
                removed += 1
        if removed:
            _write_journal(keep, path)
    return removed


def get_protected_journal_paths(
    valid_queue_ids: Optional[Iterable[Any]] = None,
    *,
    path: Optional[str] = None,
) -> set[str]:
    """Return normalized realpaths of files referenced by valid journal checkpoints."""
    valid_keys = {serialize_queue_id(q) for q in valid_queue_ids} if valid_queue_ids is not None else None
    protected: set[str] = set()
    with _journal_lock:
        data = _read_journal(path)
    for k, entry in data.items():
        if valid_keys is not None and k not in valid_keys:
            continue
        for prefix in ("dl", "out"):
            if _matches_stat(entry, prefix):
                fpath = entry.get(f"{prefix}_path")
                if fpath:
                    try:
                        protected.add(os.path.normcase(os.path.realpath(fpath)))
                    except OSError:
                        pass
    return protected
