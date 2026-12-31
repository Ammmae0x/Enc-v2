"""Stage-checkpointed job journal (`.job_journal.json`) for crash/restart resume recovery."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import threading
import time
from collections.abc import Iterable
from typing import Any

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


def _stat_file(path: str | None) -> tuple[str, int, int] | None:
    if not path or not os.path.isfile(path):
        return None
    try:
        st = os.stat(path)
        if st.st_size <= 0:
            return None
        return (str(path), int(st.st_size), int(st.st_mtime_ns))
    except OSError:
        return None


def _read_journal(
    path: str | None = None, *, strict=False
) -> dict[str, dict[str, Any]]:
    store = JOURNAL_FILE if path is None else path
    if not store or not os.path.isfile(store):
        return {}
    try:
        with open(store, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
        if isinstance(raw, dict):
            if strict and not all(isinstance(v, dict) for v in raw.values()):
                raise ValueError("Malformed checkpoint")
            return {str(k): v for k, v in raw.items() if isinstance(v, dict)}
        if strict:
            raise ValueError("Invalid journal")
    except Exception as exc:
        if strict:
            raise
        LOGS.warning(f"[journal] Failed reading {store}: {exc}")
    return {}


def _write_journal(data: dict[str, dict[str, Any]], path: str | None = None) -> None:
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
    batch_select: int | None = None,
    source_name: str | None = None,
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


def _saved_pass_index(value: Any) -> int | None:
    """Read an exact legacy pass number without treating booleans as passes."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    if isinstance(value, float) and not value.is_integer():
        return None
    try:
        index = int(value)
    except (ValueError, OverflowError):
        return None
    return index if index >= 0 else None


def record_checkpoint(
    queue_id: Any,
    stage: str,
    *,
    pass_index: int = 0,
    dl_path: str | None = None,
    out_path: str | None = None,
    template_hash: str | None = None,
    uploaded_target: str | None = None,
    batch_select: int | None = None,
    source_name: str | None = None,
    completed_passes: Iterable[int] | None = None,
    extra: dict[str, Any] | None = None,
    path: str | None = None,
) -> dict[str, Any]:
    """Persist an atomic stage checkpoint for `queue_id` with exact file size & mtime_ns."""
    key = serialize_queue_id(queue_id)
    if not key:
        return {}

    with _journal_lock:
        data = _read_journal(path)
        entry = dict(data.get(key) or {})
        if _identity_mismatches(
            entry, batch_select=batch_select, source_name=source_name
        ):
            entry = {}
        prev_pass = _saved_pass_index(entry.get("pass_index", pass_index))
        norm_stage = str(stage).upper()
        if prev_pass != int(pass_index) or norm_stage == "DOWNLOADED":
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
            for item in prev_cp if isinstance(prev_cp, list) else []:
                if (idx := _saved_pass_index(item)) is not None:
                    merged.add(idx)
            for item in completed_passes:
                if (idx := _saved_pass_index(item)) is not None:
                    merged.add(idx)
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
                previous_output = (entry.get("out_path"), entry.get("out_size"), entry.get("out_mtime_ns"))
                if out_stat != previous_output:
                    # An earlier artifact's deliveries do not cover this output.
                    entry.pop("uploaded_targets", None)
                    if isinstance(decisions := entry.get("decisions"), dict):
                        entry["decisions"] = {
                            key: value for key, value in decisions.items()
                            if key != "source_substitution_allowed"
                        }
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
    template_hash: str | None = None,
    batch_select: int | None = None,
    source_name: str | None = None,
    path: str | None = None,
) -> dict[str, Any] | None:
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
    tpl_ok = (
        (not template_hash)
        or (not entry.get("template_hash"))
        or (entry.get("template_hash") == template_hash)
    )

    def _downgrade_downloaded() -> dict[str, Any]:
        downgraded = dict(entry)
        downgraded["stage"] = "DOWNLOADED"
        downgraded["pass_index"] = int(pass_index)
        for stale_k in (
            "out_path",
            "out_size",
            "out_mtime_ns",
            "uploaded_targets",
            "dl_missing",
        ):
            downgraded.pop(stale_k, None)
        return downgraded

    if _saved_pass_index(entry.get("pass_index", 0)) != int(pass_index):
        if dl_ok and stage in (
            "DOWNLOADED",
            "PASS_DONE",
            "ENCODED",
            "MUXED",
            "UPLOADED_TG",
            "UPLOADED_TURBO",
        ):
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
    batch_select: int | None = None,
    source_name: str | None = None,
    path: str | None = None,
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
    return sorted({idx for item in raw_cp if (idx := _saved_pass_index(item)) is not None})


def clear_checkpoint(queue_id: Any, *, path: str | None = None) -> bool:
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


def prune_orphaned_checkpoints(
    valid_queue_ids: Iterable[Any], *, path: str | None = None
) -> int:
    valid_keys = {serialize_queue_id(q) for q in valid_queue_ids}
    removed = 0
    with _journal_lock:
        data = _read_journal(path)
        keep: dict[str, dict[str, Any]] = {}
        for k, entry in data.items():
            if k in valid_keys and (
                (entry.get("stage") == "PASS_DONE" and not entry.get("dl_path") and not entry.get("out_path"))
                or _matches_stat(entry, "dl") or _matches_stat(entry, "out")
            ):
                keep[k] = entry
            else:
                removed += 1
        if removed:
            _write_journal(keep, path)
    return removed


def get_protected_journal_paths(
    valid_queue_ids: Iterable[Any] | None = None,
    *,
    path: str | None = None,
    strict: bool = False,
) -> set[str]:
    """Return normalized realpaths of files referenced by valid journal checkpoints."""
    valid_keys = (
        {serialize_queue_id(q) for q in valid_queue_ids}
        if valid_queue_ids is not None
        else None
    )
    protected: set[str] = set()
    with _journal_lock:
        data = _read_journal(path, strict=strict)
    for k, entry in data.items():
        if valid_keys is not None and k not in valid_keys:
            continue
        for prefix in ("dl", "out"):
            if strict or _matches_stat(entry, prefix):
                fpath = entry.get(f"{prefix}_path")
                if fpath:
                    try:
                        protected.add(os.path.normcase(os.path.realpath(fpath)))
                    except OSError:
                        if strict:
                            raise
    return protected


class CheckpointDeferred(RuntimeError):
    """Probe infrastructure unavailable or checkpoint changed during verification."""


def probe_checkpoint_media(filename):
    import math
    import subprocess

    def probe(*args):
        try:
            result = subprocess.run(
                [
                    "ffprobe",
                    "-v",
                    "error",
                    "-select_streams",
                    "V:0",
                    *args,
                    "-of",
                    "json",
                    "-i",
                    filename,
                ],
                capture_output=True,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise CheckpointDeferred(str(exc)) from exc
        if result.returncode:
            if result.returncode < 0 or any(
                msg in result.stderr.lower()
                for msg in (
                    b"permission denied",
                    b"temporarily unavailable",
                    b"input/output error",
                    b"cannot allocate",
                    b"too many open files",
                )
            ):
                raise CheckpointDeferred("FFprobe infrastructure failure")
            return {}
        try:
            return json.loads(result.stdout)
        except ValueError as exc:
            raise CheckpointDeferred("Unreadable FFprobe response") from exc

    info = probe(
        "-show_entries",
        "format=duration,format_name,start_time:stream=codec_type,duration,start_time",
    )
    streams = info.get("streams") or []
    if not streams or streams[0].get("codec_type") != "video":
        return False
    fmt = info.get("format") or {}
    video = streams[0]

    def finite_time(value):
        try:
            seconds = float(value)
        except (ValueError, TypeError, OverflowError):
            return None
        return seconds if math.isfinite(seconds) else None

    duration = finite_time(video.get("duration"))
    start = finite_time(video.get("start_time"))
    if not duration or duration <= 0:
        duration = finite_time(fmt.get("duration"))
        start = None
    if not duration or duration <= 0:
        return False
    if start is None:
        start = finite_time(fmt.get("start_time")) or 0.0
    if duration > 4 and set(fmt.get("format_name", "").split(",")) & {
        "matroska",
        "webm",
        "mp4",
        "mov",
    }:
        end = start + duration
        tail = probe(
            "-read_intervals",
            f"{end - 2:.4f}%{end + 1:.4f}",
            "-show_entries",
            "packet=pts_time",
        )
        return any(
            float(pkt.get("pts_time") or 0) >= end - 2
            for pkt in tail.get("packets", [])
        )
    return True


async def verify_checkpoint_integrity(entry, *, path=None, validator=None):
    """Return the usable checkpoint or None. Persist repairs only against the original revision."""
    if not entry:
        return None
    if validator is None:
        from .os_utils import validate_output_file as validator
    key = entry["queue_id"]
    def _load_orig():
        with _journal_lock:
            return _read_journal(path, strict=True).get(key)

    original = await asyncio.to_thread(_load_orig)
    if original and original.get("updated_at") != entry.get("updated_at"):
        raise CheckpointDeferred("Newer checkpoint exists")

    async def valid(prefix):
        if not await asyncio.to_thread(_matches_stat, entry, prefix):
            return False
        ok, _ = await validator(entry[prefix + "_path"], checkpoint=True)
        if not await asyncio.to_thread(_matches_stat, entry, prefix):
            raise CheckpointDeferred("File changed during probe")
        return ok

    output = entry.get("stage") in (
        "ENCODED",
        "MUXED",
        "UPLOADED_TG",
        "UPLOADED_TURBO",
    ) and await valid("out")
    if output:
        repaired = dict(entry)
        if not _matches_stat(entry, "dl"):
            repaired["dl_missing"] = True
    elif await valid("dl"):
        repaired = dict(entry, stage="DOWNLOADED")
        for field in (
            "out_path",
            "out_size",
            "out_mtime_ns",
            "dl_missing",
            "uploaded_targets",
            "decisions",
        ):
            repaired.pop(field, None)
    else:
        repaired = None
    with _journal_lock:
        data = _read_journal(path, strict=True)
        if data.get(key) != original:
            raise CheckpointDeferred("Checkpoint changed while probing")
        if original and not output and repaired != original:
            if repaired:
                repaired["updated_at"] = time.time()
                data[key] = repaired
            elif original.get("completed_passes"):
                data[key] = {
                    k: original[k]
                    for k in (
                        "queue_id",
                        "batch_select",
                        "source_name",
                        "completed_passes",
                        "pass_index",
                    )
                    if k in original
                }
                data[key].update(stage="PASS_DONE", updated_at=time.time())
            else:
                data.pop(key)
            _write_journal(data, path)
    return repaired
