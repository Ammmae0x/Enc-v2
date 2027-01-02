"""Portable versioned UTF-8 JSON queue & config backup/restore (`P18`: `/qexport` & `/qimport`)."""

from __future__ import annotations

import asyncio
import base64
import copy
import json
from collections.abc import Iterator
import math
import os
import re
import secrets
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from bot import LOGS, batch_lock, config_lock, queue_lock
from bot.config import _bot
from bot.utils import web_subs
from bot.utils.bot_utils import atomic_write_chunks, atomic_write_text, get_queue
from bot.utils.bot_utils import encode_info as einfo
from bot.utils.ui_utils import html_escape
from bot.utils.file_io import file_io

BACKUP_SCHEMA_NAME = "enc_v2_backup"
BACKUP_SCHEMA_VERSION = 1
PRE_CLEAR_BACKUP_DIR = ".backups"
AUTORULES_FILE = ".autorules.json"
MAX_PRE_CLEAR_BACKUPS = 10


def _json_safe(obj: Any) -> Any:
    """Recursively convert tuples/sets/primitives into strict JSON-serializable values."""
    if obj is None or isinstance(obj, (bool, int, float, str)):
        return obj
    if isinstance(obj, (list, tuple)):
        return [_json_safe(x) for x in obj]
    if isinstance(obj, dict):
        return {str(k): _json_safe(v) for k, v in obj.items()}
    return str(obj)


def _encode_qid(qid: Any) -> tuple[Any, bool]:
    if isinstance(qid, tuple):
        return [_json_safe(x) for x in qid], True
    return _json_safe(qid), False


def _is_valid_qid_atom(val: Any) -> bool:
    if isinstance(val, bool):
        return False
    return isinstance(val, int) or (isinstance(val, str) and bool(val.strip()))


def _decode_and_validate_qid(raw_qid: Any, is_tuple: bool = False) -> tuple[bool, Any]:
    """Decode a JSON queue_id and verify it is hashable (`int`, `str`, or flat tuple of `int|str`)."""
    if isinstance(raw_qid, list):
        if not raw_qid or (not is_tuple and len(raw_qid) != 2):
            return False, None
        if not all(_is_valid_qid_atom(el) for el in raw_qid):
            return False, None
        return True, tuple(raw_qid)
    if isinstance(raw_qid, tuple):
        if not raw_qid or not all(_is_valid_qid_atom(el) for el in raw_qid):
            return False, None
        return True, raw_qid
    if _is_valid_qid_atom(raw_qid):
        return True, raw_qid
    return False, None


def _decode_qid(raw_qid: Any, is_tuple: bool = False) -> Any:
    ok, val = _decode_and_validate_qid(raw_qid, is_tuple=is_tuple)
    return val if ok else None


def _sanitize_queue_entry(entry: Any) -> list[Any] | None:
    """Serialize a queue value `[name, (sender_id, live_msg), v_f]` with `live_msg -> None`."""
    if not isinstance(entry, (list, tuple)) or len(entry) < 3:
        return None
    name = str(entry[0] or "")
    u_msg = entry[1]
    sender_id = None
    if isinstance(u_msg, (list, tuple)) and len(u_msg) >= 1:
        raw_uid = u_msg[0]
        if isinstance(raw_uid, int) and not isinstance(raw_uid, bool):
            sender_id = raw_uid
        elif isinstance(raw_uid, str) and raw_uid.lstrip("-").isdigit():
            sender_id = int(raw_uid)
        elif raw_uid is not None:
            sender_id = raw_uid
    elif hasattr(u_msg, "from_user"):
        sender_id = getattr(getattr(u_msg, "from_user", None), "id", None)

    v_f = entry[2]
    if isinstance(v_f, (list, tuple)):
        v = v_f[0] if len(v_f) > 0 else ""
        f = v_f[1] if len(v_f) > 1 else ""
        m = v_f[2] if len(v_f) > 2 else ["tg", "None"]
        n = v_f[3] if len(v_f) > 3 else None
        au = v_f[4] if len(v_f) > 4 else [True, None]
        if isinstance(m, (list, tuple)):
            m_ser = [m[0] if len(m) > 0 else "tg", m[1] if len(m) > 1 else "None"]
        else:
            m_ser = [str(m or "tg"), "None"]
        if isinstance(au, (list, tuple)):
            au_ser = [bool(au[0]) if len(au) > 0 else True, au[1] if len(au) > 1 else None]
        else:
            au_ser = [True, None]
        vf_ser = [_json_safe(v), _json_safe(f), _json_safe(m_ser), _json_safe(n), _json_safe(au_ser)]
    else:
        vf_ser = ["", "", ["tg", "None"], None, [True, None]]

    # Always strip live Pyrogram/Telethon Message handles to None
    return [name, [sender_id, None], vf_ser]


def _restore_queue_entry(raw_entry: Any) -> list[Any] | None:
    """Convert a validated JSON queue entry back into native bot `[name, (uid, None), (v, f, (m0, m1), n, (ani, uri))]`."""
    sanitized = _sanitize_queue_entry(raw_entry)
    if sanitized is None:
        return None
    name, u_msg_list, vf_list = sanitized
    u_msg = (u_msg_list[0], None)
    m_tup = (vf_list[2][0], vf_list[2][1])
    au_tup = (vf_list[4][0], vf_list[4][1])
    vf_tup = (vf_list[0], vf_list[1], m_tup, vf_list[3], au_tup)
    return [name, u_msg, vf_tup]


def sanitize_queue_snapshot(queue: dict[Any, Any] | None = None) -> dict[Any, Any]:
    """Snapshot a queue mapping into `(name, (uid, None), v_f)` entries without deep-copying live Message handles."""
    src = get_queue() if queue is None else queue
    out: dict[Any, Any] = {}
    for qid, val in list((src or {}).items()):
        restored = _restore_queue_entry(val)
        if restored is not None:
            out[qid] = restored
    return out


def _sanitize_batch_entry(val: Any) -> dict[str, Any] | None:
    """Serialize a `_bot.batch_queue` value `[qinfo, selection]` into JSON-safe dict."""
    if not isinstance(val, (list, tuple)) or len(val) < 2:
        return None
    qinfo, sel_raw = val[0], val[1]
    if not isinstance(sel_raw, dict):
        return None

    if isinstance(qinfo, dict):
        flist_raw = qinfo.get("file_list")
        name_raw = qinfo.get("name")
        hash_raw = qinfo.get("hash")
        count_raw = qinfo.get("count")
    else:
        flist_raw = getattr(qinfo, "file_list", None)
        name_raw = getattr(qinfo, "name", None)
        hash_raw = getattr(qinfo, "hash", None)
        count_raw = getattr(qinfo, "count", None)

    if not isinstance(flist_raw, (list, tuple)):
        return None
    file_list = [str(x) for x in flist_raw]
    if isinstance(count_raw, int) and not isinstance(count_raw, bool) and count_raw >= 0:
        count_val = int(count_raw)
    else:
        count_val = len(file_list)

    clean_sel: dict[str, int | None] = {}
    for sk, sv in sel_raw.items():
        if isinstance(sk, bool):
            continue
        if isinstance(sk, int):
            ik = sk
        elif isinstance(sk, str) and sk.lstrip("-").isdigit():
            ik = int(sk)
        else:
            continue
        if sv is None:
            clean_sel[str(ik)] = None
        elif isinstance(sv, int) and not isinstance(sv, bool) or isinstance(sv, str) and sv.lstrip("-").isdigit():
            clean_sel[str(ik)] = int(sv)

    return {
        "file_list": file_list,
        "name": str(name_raw) if name_raw is not None else None,
        "hash": str(hash_raw) if hash_raw is not None else None,
        "count": count_val,
        "selection": clean_sel,
    }


def _decode_batch_record(item: Any) -> tuple[Any, dict[str, Any]] | None:
    """Validate and decode a JSON `batch_queue` record; return `(qid, normalized_dict)` or `None`."""
    if not isinstance(item, dict) or item.get("queue_id") is None:
        return None
    qid_ok, qid = _decode_and_validate_qid(
        item.get("queue_id"), bool(item.get("queue_id_is_tuple", False))
    )
    if not qid_ok:
        return None

    flist_raw = item.get("file_list")
    sel_raw = item.get("selection")
    if not isinstance(flist_raw, list) or not isinstance(sel_raw, dict):
        return None
    file_list = [str(x) for x in flist_raw]

    count_raw = item.get("count")
    if isinstance(count_raw, int) and not isinstance(count_raw, bool) and count_raw >= 0:
        count_val = int(count_raw)
    else:
        count_val = len(file_list)

    selection: dict[int, int | None] = {}
    for sk, sv in sel_raw.items():
        if isinstance(sk, bool):
            continue
        if isinstance(sk, int):
            ik = sk
        elif isinstance(sk, str) and sk.lstrip("-").isdigit():
            ik = int(sk)
        else:
            continue
        if ik < 0 or (file_list and ik >= len(file_list)):
            continue
        if sv is None:
            selection[ik] = None
        elif isinstance(sv, int) and not isinstance(sv, bool) or isinstance(sv, str) and sv.lstrip("-").isdigit():
            selection[ik] = int(sv)

    name_raw = item.get("name")
    hash_raw = item.get("hash")
    return qid, {
        "file_list": file_list,
        "name": str(name_raw) if name_raw is not None else None,
        "hash": str(hash_raw) if hash_raw is not None else None,
        "count": count_val,
        "selection": selection,
    }


def _load_autorules_raw(path: str | None = None) -> list[dict[str, Any]]:
    """Read autorules via Stage 2 `autorule_utils` if installed, else from `.autorules.json`."""
    try:
        from bot.utils import autorule_utils

        for fn_name in ("load_autorules", "get_autorules", "list_autorules"):
            fn = getattr(autorule_utils, fn_name, None)
            if callable(fn):
                try:
                    res = fn(path=path) if path is not None else fn()
                except TypeError:
                    if path is not None:
                        continue
                    res = fn()
                if isinstance(res, list):
                    return [_json_safe(r) for r in res if isinstance(r, dict)]
    except ImportError:
        pass
    except Exception as exc:
        LOGS.debug(f"[backup] autorule_utils load fallback: {exc}")

    target = AUTORULES_FILE if path is None else path
    if not target or not os.path.isfile(target):
        return []
    try:
        with open(target, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
        if isinstance(raw, list):
            return [_json_safe(r) for r in raw if isinstance(r, dict)]
        if isinstance(raw, dict) and isinstance(raw.get("rules"), list):
            return [_json_safe(r) for r in raw["rules"] if isinstance(r, dict)]
    except Exception as exc:
        LOGS.debug(f"[backup] Failed reading autorules from {target}: {exc}")
    return []


def _save_autorules_raw(
    rules: list[dict[str, Any]],
    path: str | None = None,
    *,
    persist_db: bool = True,
) -> int:
    """Persist autorules via Stage 2 `autorule_utils` if available, else `.autorules.json`."""
    clean_rules = [_json_safe(r) for r in (rules or []) if isinstance(r, dict)]
    try:
        from bot.utils import autorule_utils

        fn = getattr(autorule_utils, "save_autorules", None)
        if callable(fn):
            try:
                saved = (
                    fn(clean_rules, path=path, mirror=persist_db)
                    if path is not None
                    else fn(clean_rules, mirror=persist_db)
                )
                if saved is False:
                    raise RuntimeError("Autorules persistence failed")
                return len(saved) if isinstance(saved, list) else len(clean_rules)
            except TypeError:
                try:
                    saved = fn(clean_rules, path=path) if path is not None else fn(clean_rules)
                    return len(saved) if isinstance(saved, list) else len(clean_rules)
                except TypeError:
                    if path is None:
                        saved = fn(clean_rules)
                        return len(saved) if isinstance(saved, list) else len(clean_rules)
    except ImportError:
        pass


    target = AUTORULES_FILE if path is None else path
    serialized = json.dumps(clean_rules, indent=2, ensure_ascii=False) + "\n"
    atomic_write_text(target, serialized)
    if persist_db and (path is None or target == AUTORULES_FILE):
        try:
            from bot.utils.db_utils import schedule_mongo_mirror

            schedule_mongo_mirror(serialized.rstrip("\n"), "autorules")
        except Exception:
            pass
    return len(clean_rules)


def _load_presets_raw(path: str | None = None) -> dict[str, Any]:
    from bot.utils.preset_utils import _read_raw_store

    custom, deleted_builtins = _read_raw_store(path=path)
    return {
        "presets": _json_safe(custom),
        "deleted_builtins": sorted(str(x) for x in deleted_builtins),
    }


def _sanitize_failed_jobs(failed_list: list[Any]) -> list[dict[str, Any]]:
    from bot.workers.auto.transcode import _serialize_failed_job_record

    out: list[dict[str, Any]] = []
    for item in (failed_list or []):
        if not isinstance(item, dict):
            continue
        rec = _serialize_failed_job_record(item)
        # Ensure nested job_entry live message handle is strictly None
        if isinstance(rec.get("job_entry"), list) and len(rec["job_entry"]) >= 3:
            rec["job_entry"] = _sanitize_queue_entry(rec["job_entry"])
        out.append(rec)
    return out


# Leave room for base64 expansion and queue/config data under the dashboard's 8 MiB limit.
_SUB_FILE_LIMIT = 5 << 20
_SUB_TOTAL_LIMIT = 5 << 20


def _export_subtitles(items, warnings: list[str] | None = None):
    embedded = {}
    remaining = _SUB_TOTAL_LIMIT

    def _warn(qid, path, reason):
        msg = f"Job {qid!r}: subtitle {path!r} omitted ({reason})."
        if warnings is not None:
            warnings.append(msg)
        LOGS.warning("[backup] %s", msg)

    for item in items:
        meta = item.get("meta") or {}
        if "web_subtitle" not in meta:
            continue
        qid = item.get("queue_id")
        path = meta.get("web_subtitle")
        if not isinstance(path, str):
            _warn(qid, path, "invalid subtitle path reference")
            continue
        if path in embedded:
            continue
        if not remaining:
            _warn(qid, path, "aggregate 5 MiB limit exceeded")
            continue
        try:
            source = Path(web_subs.checked(path))
            if not source.is_file():
                _warn(qid, path, "file missing")
                continue
            limit = min(remaining, _SUB_FILE_LIMIT)
            with source.open("rb") as handle:
                file_size = os.fstat(handle.fileno()).st_size
                data = handle.read(limit + 1)
        except (OSError, ValueError) as exc:
            _warn(qid, path, f"unreadable or unsafe file: {exc}")
            continue
        if not data:
            _warn(qid, path, "file empty")
        elif len(data) > limit:
            reason = (
                "single-file 5 MiB limit exceeded"
                if file_size > _SUB_FILE_LIMIT
                else "aggregate 5 MiB limit exceeded"
            )
            _warn(qid, path, reason)
        else:
            embedded[path] = base64.b64encode(data).decode("ascii")
            remaining -= len(data)
    return embedded


_MAX_SUB_ENTRIES = 200
_SUB_EXPANDED_LIMIT = 25 << 20
_SUB_PATH_RE = re.compile(r"temp/web_subs/[a-f0-9]{32}\.(srt|ass|ssa|vtt)")


def _decode_subtitles(raw):
    if not isinstance(raw, dict):
        raise ValueError("Invalid web_subtitles map")
    if len(raw) > _MAX_SUB_ENTRIES:
        raise ValueError("Too many embedded subtitle entries")
    decoded = {}
    remaining = _SUB_TOTAL_LIMIT
    for path, value in raw.items():
        if not isinstance(path, str) or not _SUB_PATH_RE.fullmatch(path):
            raise ValueError("Invalid subtitle path")
        if not isinstance(value, str) or len(value) > 4 * ((min(remaining, _SUB_FILE_LIMIT) + 2) // 3):
            raise ValueError("Invalid or oversized subtitle")
        data = base64.b64decode(value, validate=True)
        if not data or len(data) > min(remaining, _SUB_FILE_LIMIT):
            raise ValueError("Invalid or oversized subtitle")
        remaining -= len(data)
        decoded[path] = data
    return decoded


def _restore_subtitles(jobs, embedded, created, warnings, reserved):
    from bot.workers.uploaders.receipts import has_receipt_state

    # Enforce aggregate post-expansion byte quota (25 MiB) across all restored job copies.
    # Claim receipt-bearing rows first so collisions rename non-receipt rows instead of
    # invalidating an existing delivery receipt key.
    remaining_disk = _SUB_EXPANDED_LIMIT
    ordered_jobs = sorted(jobs.items(), key=lambda kv: 0 if has_receipt_state(kv[1]) else 1)
    for qid, meta in ordered_jobs:
        receipt_bound = has_receipt_state(meta)
        path = meta["web_subtitle"]
        meta.pop("subtitle_missing", None)
        try:
            if not isinstance(path, str) or meta.get("subtitle_mode") not in ("softsub", "hardsub"):
                raise ValueError
            target = Path(web_subs.checked(path))
            data = embedded.get(path)
            if data is None and not target.is_file():
                raise ValueError
            if path in reserved or (data is not None and target.exists()):
                if receipt_bound:
                    raise ValueError("Cannot safely restore a receipt-bound subtitle path")
                # Each job owns its file and can unlink it independently.
                if data is None:
                    with target.open("rb") as source:
                        data = source.read(_SUB_FILE_LIMIT + 1)
                    if not data or len(data) > _SUB_FILE_LIMIT:
                        raise ValueError
                path = f"{web_subs.ROOT}/{secrets.token_hex(16)}{target.suffix}"
            if data is not None and len(data) > remaining_disk:
                if receipt_bound:
                    raise ValueError("Receipt-bound subtitle exceeds restore quota")
                meta.pop("web_subtitle", None)
                meta.pop("subtitle_mode", None)
                warnings.append(f"Job {qid!r}: subtitle skipped (expanded restore quota exceeded).")
                continue
        except ValueError:
            if receipt_bound:
                raise ValueError("Cannot change subtitle metadata while delivery receipts exist") from None
            meta.pop("web_subtitle", None)
            meta.pop("subtitle_mode", None)
            warnings.append(f"Job {qid!r}: missing or unsafe uploaded subtitle removed.")
            continue
        if data is not None:
            web_subs.store(path, data)
            remaining_disk -= len(data)
            created.append(path)
            meta["web_subtitle"] = path
        reserved.add(path)


def _remove_created(paths):
    for path in paths:
        web_subs.discard({"web_subtitle": path})


def build_backup_payload(
    *,
    queue: dict[Any, Any] | None = None,
    queue_meta: dict[Any, Any] | None = None,
    batch_queue: dict[Any, Any] | None = None,
    failed_jobs: list[dict[str, Any]] | None = None,
    presets_path: str | None = None,
    autorules_path: str | None = None,
    settings_dict: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a versioned, sanitized UTF-8 JSON-serializable backup payload."""
    from bot.workers.handlers.settings import snapshot_runtime_settings

    q_src = get_queue() if queue is None else queue
    qm_src = (getattr(_bot, "queue_meta", None) or {}) if queue_meta is None else queue_meta
    bq_src = (getattr(_bot, "batch_queue", None) or {}) if batch_queue is None else batch_queue
    fj_src = (getattr(_bot, "failed_jobs", None) or []) if failed_jobs is None else failed_jobs
    settings_snap = snapshot_runtime_settings() if settings_dict is None else dict(settings_dict)

    now_ts = time.time()
    export_warnings: list[str] = []
    q_items: list[dict[str, Any]] = []
    for qid, val in list((q_src or {}).items()):
        san_entry = _sanitize_queue_entry(val)
        if san_entry is None:
            export_warnings.append(f"Skipped malformed queue entry {qid!r}.")
            continue
        enc_qid, is_tup = _encode_qid(qid)
        q_items.append(
            {
                "queue_id": enc_qid,
                "queue_id_is_tuple": is_tup,
                "entry": san_entry,
            }
        )

    qm_items: list[dict[str, Any]] = []
    for qid, meta in list((qm_src or {}).items()):
        if not isinstance(meta, dict):
            export_warnings.append(f"Skipped non-object queue_meta entry {qid!r}.")
            continue
        if not meta:
            continue
        enc_qid, is_tup = _encode_qid(qid)
        qm_items.append(
            {
                "queue_id": enc_qid,
                "queue_id_is_tuple": is_tup,
                "meta": _json_safe(meta),
            }
        )

    bq_items: list[dict[str, Any]] = []
    for qid, bval in list((bq_src or {}).items()):
        san_batch = _sanitize_batch_entry(bval)
        if san_batch is None:
            export_warnings.append(f"Skipped malformed batch_queue entry {qid!r}.")
            continue
        enc_qid, is_tup = _encode_qid(qid)
        bq_items.append(
            {
                "queue_id": enc_qid,
                "queue_id_is_tuple": is_tup,
                **san_batch,
            }
        )

    web_subtitles = _export_subtitles(qm_items, warnings=export_warnings)
    payload = {
        "schema": BACKUP_SCHEMA_NAME,
        "version": BACKUP_SCHEMA_VERSION,
        "exported_at": datetime.fromtimestamp(now_ts, tz=UTC).isoformat(),
        "exported_ts": round(now_ts, 3),
        "queue": q_items,
        "queue_meta": qm_items,
        "web_subtitles": web_subtitles,
        "batch_queue": bq_items,
        "failed_jobs": _sanitize_failed_jobs(list(fj_src)),
        "quarantine": _json_safe(dict(_bot.quarantine or {})),
        "presets": _load_presets_raw(path=presets_path),
        "autorules": _load_autorules_raw(path=autorules_path),
        "settings": _json_safe(settings_snap),
    }
    if export_warnings:
        payload["export_warnings"] = export_warnings
    return payload


def serialize_backup_json(payload: dict[str, Any]) -> str:
    """Serialize backup payload to UTF-8 JSON string."""
    return json.dumps(payload, indent=2, ensure_ascii=False) + "\n"


def iter_backup_bytes(payload: dict[str, Any], *, allow_nan: bool = True) -> Iterator[bytes]:
    """Emit the same indented JSON without widening the whole document for one emoji.

    Use the fast stdlib encoder on batches of records. Other sections (notably
    embedded subtitles) can contain large strings, so stream those by token.
    """
    encoder = json.JSONEncoder(indent=2, ensure_ascii=False, allow_nan=allow_nan)
    if not payload:
        yield b"{}\n"
        return
    yield b"{"
    for index, (key, value) in enumerate(payload.items()):
        yield (b",\n  " if index else b"\n  ") + encoder.encode(key).encode() + b": "
        if isinstance(value, list) and value:
            yield b"["
            for start in range(0, len(value), 128):
                # Drop the array delimiters and closing newline. Literal newlines inside
                # strings are escaped by JSON, so only indentation changes.
                rows = encoder.encode(value[start:start + 128]).removeprefix("[").removesuffix("\n]")
                if start:
                    yield b","
                yield rows.replace("\n", "\n  ").encode()
            yield b"\n  ]"
        else:
            for token in encoder.iterencode(value):
                yield token.replace("\n", "\n  ").encode()
    yield b"\n}\n"


def write_backup_file(
    path: str,
    payload: dict[str, Any] | None = None,
) -> tuple[str, dict[str, Any]]:
    """Atomically write a UTF-8 JSON backup file and return `(path, payload)`."""
    data = build_backup_payload() if payload is None else payload
    atomic_write_chunks(path, iter_backup_bytes(data))
    return path, data


def list_pre_clear_backups(backup_dir: str | None = None) -> list[str]:
    """Return available pre-clear snapshot paths sorted newest-first."""
    target_dir = PRE_CLEAR_BACKUP_DIR if backup_dir is None else backup_dir
    if not target_dir or not os.path.isdir(target_dir):
        return []
    try:
        candidates = []
        for name in os.listdir(target_dir):
            if not name.startswith("pre_clear_") or not name.endswith(".json"):
                continue
            path = os.path.join(target_dir, name)
            if not os.path.isfile(path):
                continue
            try:
                mtime = os.path.getmtime(path)
            except FileNotFoundError:
                # Another backup may have rotated this snapshot since listing.
                continue
            candidates.append((mtime, name, path))
        candidates.sort(reverse=True)
        return [path for _, _, path in candidates]
    except OSError:
        return []


def get_latest_pre_clear_backup(
    backup_dir: str | None = None,
) -> tuple[str, dict[str, Any]] | None:
    """Load and return `(path, payload_dict)` for the newest valid pre-clear snapshot, or `None`."""
    for path in list_pre_clear_backups(backup_dir=backup_dir):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            valid, _, bundle = validate_backup_payload(data)
            if valid and bundle is not None and bundle["queue_present"]:
                LOGS.info("[backup] Selected pre-clear snapshot %s", os.path.basename(path))
                return path, data
            LOGS.warning("[backup] Skipping invalid pre-clear snapshot %s", os.path.basename(path))
        except (OSError, ValueError, RecursionError):
            LOGS.warning("[backup] Skipping unreadable pre-clear snapshot %s", os.path.basename(path))
    return None


def save_pre_clear_backup(
    *,
    backup_dir: str | None = None,
    payload: dict[str, Any] | None = None,
    max_keep: int = MAX_PRE_CLEAR_BACKUPS,
) -> tuple[str, dict[str, Any]]:
    """Save a local pre-clear JSON backup before `/clear all` executes, rotating old files."""
    target_dir = PRE_CLEAR_BACKUP_DIR if backup_dir is None else backup_dir
    os.makedirs(target_dir, exist_ok=True)
    stamp = datetime.now(tz=UTC).strftime("%Y%m%d_%H%M%S")
    fname = f"pre_clear_{stamp}_{secrets.token_hex(3)}.json"
    out_path = os.path.join(target_dir, fname)
    path, data = write_backup_file(out_path, payload=payload)

    # Bound disk usage by keeping only the newest `max_keep` pre-clear snapshots
    try:
        keep = max(1, int(max_keep or MAX_PRE_CLEAR_BACKUPS))
        existing = list_pre_clear_backups(backup_dir=target_dir)
        for stale in existing[keep:]:
            try:
                os.remove(stale)
            except OSError:
                pass
    except OSError:
        pass

    return path, data


class _ValidatedBackup(dict):
    """An in-process normalization result. A JSON field cannot confer this type."""


def validate_backup_payload(
    raw: Any,
) -> tuple[bool, str | None, dict[str, Any] | None]:
    """Validate and normalize a decoded `/qexport` JSON payload.

    Returns `(ok, error_message_or_None, normalized_bundle_or_None)`.
    """
    if not isinstance(raw, dict):
        return False, "Backup JSON root must be an object ({...}).", None

    schema = raw.get("schema")
    if schema is not None and str(schema).strip() != BACKUP_SCHEMA_NAME:
        return False, f"Unsupported backup schema {schema!r} (expected {BACKUP_SCHEMA_NAME!r}).", None

    ver = raw.get("version")
    if isinstance(ver, bool) or not isinstance(ver, int):
        return False, "Missing or invalid integer 'version' field in backup.", None
    if ver < 1 or ver > BACKUP_SCHEMA_VERSION:
        return (
            False,
            f"Unsupported backup schema version {ver} (supported: 1..{BACKUP_SCHEMA_VERSION}).",
            None,
        )

    known_sections = ("queue", "queue_meta", "batch_queue", "failed_jobs", "presets", "autorules", "settings")
    if not any(sec in raw for sec in known_sections):
        return False, "Backup contains none of the recognized sections (queue, presets, autorules, settings).", None

    try:
        subtitles = _decode_subtitles(raw.get("web_subtitles", {}))
    except ValueError:
        return False, "Invalid or oversized embedded subtitle data.", None

    # 1. Validate & normalize queue_meta first so we can map by decoded queue_id
    raw_qm = raw.get("queue_meta")
    meta_by_qid: dict[Any, dict[str, Any]] = {}
    if raw_qm is not None:
        if isinstance(raw_qm, list):
            for idx, item in enumerate(raw_qm):
                if not isinstance(item, dict) or "queue_id" not in item or not isinstance(item.get("meta"), dict):
                    return False, f"Invalid queue_meta entry at index {idx}.", None
                qid_ok, qid = _decode_and_validate_qid(item["queue_id"], bool(item.get("queue_id_is_tuple", False)))
                if not qid_ok:
                    return False, f"Invalid/unhashable queue_id in queue_meta at index {idx}.", None
                meta_by_qid[qid] = copy.deepcopy(item["meta"])
        elif isinstance(raw_qm, dict):
            for k, v in raw_qm.items():
                if not isinstance(v, dict):
                    return False, f"Invalid queue_meta value for key {k!r}.", None
                meta_by_qid[k] = copy.deepcopy(v)
        else:
            return False, "'queue_meta' must be a list or object.", None

    # 2. Validate & normalize queue
    raw_q = raw.get("queue")
    norm_queue: list[tuple[Any, list[Any], dict[str, Any] | None]] = []
    if raw_q is not None:
        if not isinstance(raw_q, list):
            return False, "'queue' must be a list of queue entries.", None
        for idx, item in enumerate(raw_q):
            if not isinstance(item, dict) or item.get("queue_id") is None or "entry" not in item:
                return False, f"Invalid queue entry at index {idx} (expected queue_id and entry).", None
            qid_ok, qid = _decode_and_validate_qid(item["queue_id"], bool(item.get("queue_id_is_tuple", False)))
            if not qid_ok:
                return False, f"Invalid/unhashable queue_id in queue at index {idx}.", None
            restored_entry = _restore_queue_entry(item["entry"])
            if restored_entry is None:
                return False, f"Malformed queue entry payload at index {idx}.", None
            try:
                is_url = bool(restored_entry[2][4][0])
                raw_url = str(restored_entry[2][4][1] or "").strip() if is_url else ""
            except (TypeError, IndexError):
                raw_url = ""
            if raw_url and not raw_url.lower().startswith(("http://", "https://", "magnet:")):
                return False, f"Disallowed URL scheme in queue entry at index {idx}.", None
            inline_meta = item.get("meta") if isinstance(item.get("meta"), dict) else None
            eff_meta = copy.deepcopy(meta_by_qid.get(qid) or inline_meta or {}) or None
            norm_queue.append((qid, restored_entry, eff_meta))

    # 3. Validate failed_jobs
    if "quarantine" in raw:
        from bot.utils.quarantine_utils import validate as validate_quarantine
        try:
            validate_quarantine(raw["quarantine"])
        except (TypeError, ValueError, AttributeError):
            return False, "Invalid quarantine data", None
    raw_fj = raw.get("failed_jobs")
    norm_failed: list[dict[str, Any]] = []
    if raw_fj is not None:
        if not isinstance(raw_fj, list):
            return False, "'failed_jobs' must be a list.", None
        from bot.workers.auto.transcode import _deserialize_failed_job_record

        for idx, item in enumerate(raw_fj):
            if not isinstance(item, dict):
                return False, f"Invalid failed_jobs entry at index {idx}.", None
            raw_fqid = item.get("queue_id")
            decoded_fqid = None
            if raw_fqid is not None:
                qid_ok, decoded_fqid = _decode_and_validate_qid(
                    raw_fqid, bool(item.get("queue_id_is_tuple", False))
                )
                if not qid_ok:
                    return False, f"Invalid/unhashable queue_id in failed_jobs at index {idx}.", None
            des = _deserialize_failed_job_record(item)
            if raw_fqid is not None:
                des["queue_id"] = decoded_fqid
            if isinstance(des.get("job_entry"), list) and len(des["job_entry"]) >= 3:
                des["job_entry"] = _restore_queue_entry(des["job_entry"])
            norm_failed.append(des)

    # 3b. Validate & normalize batch_queue (skipping malformed entries safely)
    raw_bq = raw.get("batch_queue")
    norm_batches: list[tuple[Any, dict[str, Any]]] | None = None
    if raw_bq is not None:
        if not isinstance(raw_bq, list):
            return False, "'batch_queue' must be a list.", None
        norm_batches = []
        for item in raw_bq:
            decoded_batch = _decode_batch_record(item)
            if decoded_batch is not None:
                norm_batches.append(decoded_batch)

    # 4. Validate presets
    raw_pre = raw.get("presets")
    norm_presets: dict[str, Any] | None = None
    if raw_pre is not None:
        if not isinstance(raw_pre, dict):
            return False, "'presets' must be an object.", None
        if "presets" in raw_pre:
            if not isinstance(raw_pre["presets"], dict):
                return False, "'presets.presets' must be an object.", None
            del_b = raw_pre.get("deleted_builtins") or []
            if not isinstance(del_b, list):
                return False, "'presets.deleted_builtins' must be a list.", None
            presets_map = raw_pre["presets"]
            deleted_list = [str(x).strip().lower() for x in del_b if x]
        else:
            presets_map = raw_pre
            deleted_list = []
        from bot.utils.preset_utils import validate_preset_command

        for pk, pv in presets_map.items():
            if isinstance(pv, str):
                if not pv.strip():
                    return False, f"Preset {pk!r} command cannot be empty.", None
                try:
                    validate_preset_command(pv)
                except ValueError as exc:
                    return False, f"Preset {pk!r} command rejected: {exc}", None
            elif isinstance(pv, dict):
                if "command" in pv and pv["command"] is not None and not isinstance(pv["command"], str):
                    return False, f"Preset {pk!r} 'command' must be a string.", None
                if isinstance(pv.get("command"), str) and pv["command"].strip():
                    try:
                        validate_preset_command(pv["command"])
                    except ValueError as exc:
                        return False, f"Preset {pk!r} command rejected: {exc}", None
                if "updated_at" in pv and pv["updated_at"] is not None:
                    if isinstance(pv["updated_at"], bool):
                        return False, f"Preset {pk!r} 'updated_at' must be numeric.", None
                    try:
                        u_val = float(pv["updated_at"])
                        if not math.isfinite(u_val):
                            raise ValueError("non-finite")
                    except (TypeError, ValueError):
                        return False, f"Preset {pk!r} 'updated_at' must be a finite number.", None
            elif pv is not None:
                return False, f"Preset {pk!r} must be a string or object.", None
        norm_presets = {
            "presets": copy.deepcopy(presets_map),
            "deleted_builtins": deleted_list,
        }

    # 5. Validate autorules
    raw_ar = raw.get("autorules")
    norm_autorules: list[dict[str, Any]] | None = None
    if raw_ar is not None:
        if not isinstance(raw_ar, list) or not all(isinstance(r, dict) for r in raw_ar):
            return False, "'autorules' must be a list of rule objects.", None
        norm_autorules = [copy.deepcopy(r) for r in raw_ar]

    # 6. Validate settings
    raw_set = raw.get("settings")
    norm_settings: dict[str, Any] | None = None
    if raw_set is not None:
        if not isinstance(raw_set, dict):
            return False, "'settings' must be an object.", None
        norm_settings = copy.deepcopy(raw_set)

    # 7. Validate optional export_warnings metadata
    raw_ew = raw.get("export_warnings")
    norm_export_warnings: list[str] = []
    if raw_ew is not None:
        if not isinstance(raw_ew, list) or not all(isinstance(w, str) for w in raw_ew):
            return False, "'export_warnings' must be a list of strings.", None
        norm_export_warnings = [w for w in raw_ew if w.strip()]

    return True, None, _ValidatedBackup({
        "_validated": True,
        "version": ver,
        "queue_present": isinstance(raw.get("queue"), list),
        "queue": norm_queue,
        "queue_meta": meta_by_qid,
        "web_subtitles": subtitles,
        "export_warnings": norm_export_warnings,
        "batch_queue": norm_batches,
        "quarantine": raw.get("quarantine"),
        "failed_jobs": norm_failed if raw_fj is not None else None,
        "presets": norm_presets,
        "autorules": norm_autorules,
        "settings": norm_settings,
    })


def _restore_presets(
    norm_presets: dict[str, Any],
    *,
    mode: str,
    presets_path: str | None = None,
    persist_db: bool = True,
) -> int:
    from bot.utils.preset_utils import (
        _presets_lock,
        _read_raw_store,
        _write_raw_store,
        normalize_preset_name,
        validate_preset_command,
    )

    incoming_raw = norm_presets.get("presets") or {}
    incoming_del = set(norm_presets.get("deleted_builtins") or [])
    valid_incoming: dict[str, dict[str, Any]] = {}
    for k, v in incoming_raw.items():
        try:
            key = normalize_preset_name(k)
        except ValueError:
            continue
        if isinstance(v, str) and v.strip():
            valid_cmd = validate_preset_command(v)
            valid_incoming[key] = {"command": valid_cmd, "description": "", "updated_at": time.time(), "custom": True}
        elif isinstance(v, dict) and str(v.get("command") or "").strip():
            valid_cmd = validate_preset_command(str(v["command"]))
            valid_incoming[key] = {
                "command": valid_cmd,
                "description": str(v.get("description") or "").strip(),
                "updated_at": float(v.get("updated_at") or time.time()),
                "custom": True,
            }

    with _presets_lock:
        if mode == "replace":
            custom = valid_incoming
            deleted_builtins = incoming_del - set(valid_incoming.keys())
        else:
            custom, deleted_builtins = _read_raw_store(path=presets_path)
            for k, v in valid_incoming.items():
                custom[k] = v
                deleted_builtins.discard(k)
        try:
            if _write_raw_store(custom, deleted_builtins, path=presets_path, mirror=persist_db) is False:
                raise RuntimeError("Preset persistence failed")
        except TypeError:
            if _write_raw_store(custom, deleted_builtins, path=presets_path) is False:
                raise RuntimeError("Preset persistence failed")
    return len(valid_incoming)


def _autorule_semantic_key(rule: dict[str, Any]) -> str:
    """Canonical dedup key ignoring non-semantic timestamps (`created_at`, `updated_at`, `id`)."""
    if "matchers" in rule or "actions" in rule:
        core = {
            "matchers": rule.get("matchers"),
            "actions": rule.get("actions"),
        }
    else:
        core = {k: v for k, v in rule.items() if k not in ("created_at", "updated_at", "id")}
    return json.dumps(core, sort_keys=True, ensure_ascii=False)


def _restore_autorules(
    norm_autorules: list[dict[str, Any]],
    *,
    mode: str,
    autorules_path: str | None = None,
    persist_db: bool = True,
) -> int:
    norm_fn = None
    try:
        from bot.utils import autorule_utils

        norm_fn = getattr(autorule_utils, "_normalize_loaded_rule", None)
    except ImportError:
        norm_fn = None

    validated_incoming: list[dict[str, Any]] = []
    for r in norm_autorules:
        if callable(norm_fn):
            nr = norm_fn(r)
            if nr is not None:
                validated_incoming.append(nr)
        elif isinstance(r, dict):
            validated_incoming.append(r)

    if mode == "replace":
        return _save_autorules_raw(validated_incoming, path=autorules_path, persist_db=persist_db)
    existing = _load_autorules_raw(path=autorules_path)
    seen = {_autorule_semantic_key(r) for r in existing if isinstance(r, dict)}
    added = 0
    for rule in validated_incoming:
        sig = _autorule_semantic_key(rule)
        if sig not in seen:
            existing.append(rule)
            seen.add(sig)
            added += 1
    if _save_autorules_raw(existing, path=autorules_path, persist_db=persist_db) is False:
        raise RuntimeError("Autorules persistence failed")
    return added


def _plan_failed_jobs_restore(
    cur_failed: list[Any],
    inc_failed: list[dict[str, Any]],
    mode: str,
    max_failed_jobs: int,
) -> tuple[list[dict[str, Any]], int, str | None]:
    """Plan failed_jobs merge/replace without silent truncation or eviction."""
    if mode == "replace":
        deduped: list[dict[str, Any]] = []
        seen_pos: dict[Any, int] = {}
        for rec in inc_failed:
            fqid = rec.get("queue_id")
            if fqid is not None and fqid in seen_pos:
                deduped[seen_pos[fqid]] = copy.deepcopy(rec)
            else:
                if fqid is not None:
                    seen_pos[fqid] = len(deduped)
                deduped.append(copy.deepcopy(rec))
        if len(deduped) > max_failed_jobs:
            warning = (
                f"Failed-jobs restore contains {len(deduped)} records, exceeding capacity ({max_failed_jobs}). "
                "Refused destructive truncation; existing failed snapshots were left untouched. "
                "Retry or clear /failed entries first."
            )
            return list(cur_failed), 0, warning
        return deduped, len(deduped), None

    existing = [copy.deepcopy(item) for item in cur_failed if isinstance(item, dict)]
    existing_fqids = {
        item.get("queue_id")
        for item in existing
        if item.get("queue_id") is not None
    }
    new_records: list[dict[str, Any]] = []
    seen_new_fqids: set[Any] = set()
    for rec in inc_failed:
        fqid = rec.get("queue_id")
        if fqid is not None and (fqid in existing_fqids or fqid in seen_new_fqids):
            continue
        new_records.append(copy.deepcopy(rec))
        if fqid is not None:
            seen_new_fqids.add(fqid)
    projected_total = len(existing) + len(new_records)
    if projected_total > max_failed_jobs:
        warning = (
            f"Failed-jobs merge would reach {projected_total} records "
            f"(capacity {max_failed_jobs}: {len(existing)} existing + {len(new_records)} new). "
            "Refused destructive truncation; existing failed snapshots were left untouched. "
            "Retry or clear /failed entries first."
        )
        return existing, 0, warning
    return existing + new_records, len(new_records), None


async def restore_backup_payload(
    raw_or_bundle: dict[str, Any],
    *,
    mode: str = "merge",
    presets_path: str | None = None,
    autorules_path: str | None = None,
    settings_path: str | None = None,
    persist_db: bool = True,
    dry_run: bool = False,
    confirm_empty: bool = False,
) -> dict[str, Any]:
    """Validate (if raw) and restore a backup into live bot state under `queue_lock` with single `save2db()`."""
    eff_mode = str(mode or "merge").strip().lower()
    if eff_mode not in ("merge", "replace"):
        raise ValueError(f"Invalid import mode {mode!r}. Use 'merge' or 'replace'.")

    # Only skip validation when given an explicitly tagged normalized bundle from validate_backup_payload()
    if not isinstance(raw_or_bundle, _ValidatedBackup):
        ok, err, bundle = validate_backup_payload(raw_or_bundle)
        if not ok or bundle is None:
            raise ValueError(err or "Invalid backup payload.")
    else:
        bundle = raw_or_bundle

    if eff_mode == "replace":
        if not bundle["queue_present"]:
            raise ValueError("A backup without a queue list supports merge only.")
        if not bundle["queue"] and not dry_run and confirm_empty is not True:
            raise ValueError("Empty queue would clear idle jobs. Use replace --confirm-empty to confirm.")

    from bot.utils import db_utils
    from bot.utils.db_utils import save2db, save2db_queue_and_batches
    from bot.utils.queue_utils import bump_queue_version
    from bot.workers.auto.transcode import _MAX_FAILED_JOBS, persist_failed_jobs
    from bot.workers.handlers.queue import sync_active_queue_uids
    from bot.workers.handlers.queue_enqueue import insert_restore_rows
    from bot.workers.handlers.settings import apply_settings_dict, save_settings_store

    queue_added = 0
    queue_skipped_qid = 0
    queue_skipped_uid = 0
    queue_total = 0
    batches_restored = 0
    batches_pruned = 0
    failed_restored = 0
    preserved_active = False
    preserved_in_flight = 0

    async with queue_lock, batch_lock, config_lock:
        inc_failed = bundle.get("failed_jobs")
        planned_failed: list[dict[str, Any]] | None = None
        planned_failed_restored = 0
        failed_jobs_warning: str | None = None
        if inc_failed is not None:
            cur_failed_existing = getattr(_bot, "failed_jobs", None)
            if not isinstance(cur_failed_existing, list):
                cur_failed_existing = []
            planned_failed, planned_failed_restored, failed_jobs_warning = _plan_failed_jobs_restore(
                cur_failed_existing, inc_failed, eff_mode, _MAX_FAILED_JOBS
            )
            if failed_jobs_warning:
                LOGS.warning("[backup] %s", failed_jobs_warning)
                if not dry_run:
                    raise ValueError(failed_jobs_warning)

        in_flight_qids: set[Any] = set()
        try:
            from bot.workers.auto.pipeline import upload_pipeline

            in_flight_qids = set(upload_pipeline.in_flight_qids)
        except Exception:
            in_flight_qids = set()

        queue = get_queue()
        meta_map = getattr(_bot, "queue_meta", None)
        if not isinstance(meta_map, dict):
            meta_map = {}
            _bot.queue_meta = meta_map
        bqueue = getattr(_bot, "batch_queue", None)
        if not isinstance(bqueue, dict):
            bqueue = {}
            _bot.batch_queue = bqueue

        prev_queue = dict(queue)
        if dry_run:
            # The preview simulates only outer mapping mutations, and its
            # diff reads only the old queue/batch keys. Rollback snapshots
            # are never consumed because this path returns before publishing.
            prev_bqueue = dict(bqueue)
            queue, meta_map, bqueue = dict(queue), dict(meta_map), dict(bqueue)
        else:
            prev_meta = copy.deepcopy(meta_map)
            prev_bqueue = {
                k: ([v[0], dict(v[1])] if isinstance(v, list) and len(v) == 2 and isinstance(v[1], dict) else v)
                for k, v in bqueue.items()
            }
            cur_failed_snap = getattr(_bot, "failed_jobs", None)
            prev_failed = copy.deepcopy(cur_failed_snap) if isinstance(cur_failed_snap, list) else None
            cur_overrides_snap = getattr(_bot, "job_map_overrides", None)
            prev_overrides = copy.deepcopy(cur_overrides_snap) if isinstance(cur_overrides_snap, dict) else None
            try:
                from bot.workers.auto import transcode as _tc_snap_mod

                cur_attempts_snap = getattr(_tc_snap_mod, "_job_attempts", None)
                prev_attempts = dict(cur_attempts_snap) if isinstance(cur_attempts_snap, dict) else None
            except Exception:
                prev_attempts = None
        # Take the config undo snapshot BEFORE publishing planned_failed.
        # Otherwise undo() captures imported failed rows and reintroduces
        # them after the queue rollback has restored the original rows.
        undo = None
        prior_mirrors: dict[str, str] = {}
        if not dry_run and any(bundle.get(k) is not None for k in (
            "presets", "settings", "autorules", "quarantine", "failed_jobs"
        )):
            undo = await asyncio.to_thread(_config_undo, bundle, presets_path, autorules_path, settings_path)
            if persist_db and db_utils.database:
                for store in ("failed_jobs", "quarantine"):
                    if bundle.get(store) is not None:
                        prior_mirrors[store] = await _prior_mongo_config_payload(db_utils, undo, store)

        active_id = getattr(einfo, "queue_id", None)
        if eff_mode == "replace":
            old_queue_keys = list(queue.keys())
            protected_qids: list[Any] = []
            if active_id is not None and active_id in queue:
                protected_qids.append(active_id)
                preserved_active = True
            for qk in old_queue_keys:
                if qk in in_flight_qids and qk not in protected_qids:
                    protected_qids.append(qk)
                    preserved_in_flight += 1

            protected_all = set(protected_qids) | set(in_flight_qids)
            if active_id is not None and active_id in queue:
                protected_all.add(active_id)
            protected_override_keys = set(protected_all)
            for pk in list(protected_all):
                if isinstance(pk, tuple) and len(pk) == 2:
                    protected_override_keys.add(f"{pk[0]}:{pk[1]}")
                    protected_override_keys.add(str(pk))

            protected_entries = [
                (
                    pk,
                    queue[pk],
                    copy.deepcopy(meta_map[pk]) if isinstance(meta_map.get(pk), dict) else None,
                )
                for pk in protected_qids
            ]
            queue.clear()
            meta_map.clear()
            for pk, p_entry, p_meta in protected_entries:
                queue[pk] = p_entry
                if p_meta is not None:
                    meta_map[pk] = p_meta

            for bk in [k for k in list(bqueue.keys()) if k not in protected_override_keys]:
                bqueue.pop(bk, None)
                batches_pruned += 1

            if not dry_run:
                overrides = getattr(_bot, "job_map_overrides", None)
                if isinstance(overrides, dict):
                    for ok in [k for k in list(overrides.keys()) if k not in protected_override_keys]:
                        overrides.pop(ok, None)
                try:
                    from bot.workers.auto import transcode as _tc_mod

                    attempts = getattr(_tc_mod, "_job_attempts", None)
                    if isinstance(attempts, dict):
                        for ak in [k for k in list(attempts.keys()) if k not in protected_override_keys]:
                            attempts.pop(ak, None)
                except Exception:
                    pass

        # Build deduplication indexes across existing queue_id and file_unique_id
        seen_qids: set[Any] = set(queue.keys())
        seen_uids: set[str] = set()
        for existing_qid in queue:
            em = meta_map.get(existing_qid)
            if isinstance(em, dict):
                uid = str(em.get("file_unique_id") or "").strip()
                if uid:
                    seen_uids.add(uid)

        subtitle_jobs = {}
        reserved = {m["web_subtitle"] for m in meta_map.values()
                    if isinstance(m, dict) and isinstance(m.get("web_subtitle"), str)}
        skipped_uid_qids: set[Any] = set()
        staged_rows = []
        for qid, entry, meta in (bundle.get("queue") or []):
            if qid in seen_qids:
                queue_skipped_qid += 1
                continue
            uid = str((meta or {}).get("file_unique_id") or "").strip() if isinstance(meta, dict) else ""
            metadata = meta or {}
            is_force_dup = metadata.get("force_dup") is True
            if "force_dup" not in metadata and isinstance(qid, tuple) and len(qid) == 2:
                source = metadata.get("source")
                is_force_dup = bool(
                    type(qid[0]) is int and isinstance(qid[1], str)
                    and re.fullmatch(r"[0-9]+_[0-9a-fA-F]{4}", qid[1])
                    and source in (None, "telegram", "tg") and not entry[2][4][0]
                )
            if uid and uid in seen_uids and not is_force_dup:
                queue_skipped_uid += 1
                skipped_uid_qids.add(qid)
                continue
            if isinstance(meta, dict) and meta:
                meta_map[qid] = copy.deepcopy(meta)
                if "web_subtitle" in meta:
                    subtitle_jobs[qid] = dict(meta_map[qid])
            staged_rows.append((qid, copy.deepcopy(entry)))
            seen_qids.add(qid)
            if uid:
                seen_uids.add(uid)
            queue_added += 1

        insert_restore_rows(queue, staged_rows, meta_map)

        # Restore batch_queue entries (skipping malformed or UID-dedup-rejected entries)
        inc_batches = bundle.get("batch_queue")
        if inc_batches:
            from bot.utils.bot_utils import Qbit_c

            for bqid, brec in inc_batches:
                if bqid not in queue or bqid in skipped_uid_qids or bqid in bqueue:
                    continue
                if not isinstance(brec, dict):
                    continue
                flist = brec.get("file_list")
                sel = brec.get("selection")
                if not isinstance(flist, list) or not isinstance(sel, dict):
                    continue
                raw_cnt = brec.get("count")
                cnt_val = int(raw_cnt) if isinstance(raw_cnt, int) and not isinstance(raw_cnt, bool) else len(flist)
                qinfo = Qbit_c(count=cnt_val, flist=list(flist))
                qinfo.name = brec.get("name")
                qinfo.hash = brec.get("hash")
                bqueue[bqid] = [qinfo, dict(sel)]
                batches_restored += 1

        if dry_run:
            return await asyncio.to_thread(
                _preview_diff, bundle, eff_mode, prev_queue, prev_bqueue,
                set(queue), set(bqueue), protected_all if eff_mode == "replace" else set(),
                queue_added, batches_restored, presets_path, autorules_path,
                subtitle_jobs,
                extra_warnings=[failed_jobs_warning] if failed_jobs_warning else None,
            )
        sync_active_queue_uids()
        bump_queue_version()
        queue_total = len(queue)

        # Restore failed_jobs inside lock for consistent snapshot without truncating or evicting existing receipts
        if planned_failed is not None:
            cur_failed = getattr(_bot, "failed_jobs", None)
            if not isinstance(cur_failed, list):
                cur_failed = []
                _bot.failed_jobs = cur_failed
            cur_failed[:] = planned_failed
            failed_restored = planned_failed_restored

        async def _rollback_queue_state_locked() -> None:
            queue.clear()
            queue.update(prev_queue)
            meta_map.clear()
            meta_map.update(prev_meta)
            bqueue.clear()
            bqueue.update(prev_bqueue)
            if prev_failed is not None:
                cur_f = getattr(_bot, "failed_jobs", None)
                if isinstance(cur_f, list):
                    cur_f[:] = prev_failed
                else:
                    _bot.failed_jobs = list(prev_failed)
            if prev_overrides is not None:
                cur_ov = getattr(_bot, "job_map_overrides", None)
                if isinstance(cur_ov, dict):
                    cur_ov.clear()
                    cur_ov.update(prev_overrides)
            if prev_attempts is not None:
                try:
                    from bot.workers.auto import transcode as _tc_rb_mod

                    cur_att = getattr(_tc_rb_mod, "_job_attempts", None)
                    if isinstance(cur_att, dict):
                        cur_att.clear()
                        cur_att.update(prev_attempts)
                except Exception:
                    pass
            sync_active_queue_uids()
            bump_queue_version()
            if created:
                await file_io(_remove_created, created)

        created = []
        warnings = []
        if subtitle_jobs:
            try:
                # The worker owns the staged metadata and newly created files.
                # Even repeated cancellation must settle the writer before rollback
                # can remove those files and release queue/batch ownership.
                await file_io(
                    _restore_subtitles, subtitle_jobs, bundle.get("web_subtitles", {}),
                    created, warnings, reserved,
                )
                meta_map.update(subtitle_jobs)
            except BaseException:
                await _rollback_queue_state_locked()
                raise

        if persist_db:
            batches_modified = batches_restored > 0 or batches_pruned > 0
            saved = False
            try:
                saved = bool(
                    await save2db_queue_and_batches()
                    if batches_modified
                    else await save2db()
                )
            except asyncio.CancelledError as exc:
                if getattr(exc, "outcome", "failed") == "failed":
                    await _rollback_queue_state_locked()
                raise
            except Exception as exc:
                if getattr(exc, "outcome", None) == "unknown":
                    raise
                await _rollback_queue_state_locked()
                label = "queue and batch queue" if batches_modified else "queue"
                raise RuntimeError(
                    f"Backup restore failed: unable to persist {label} state to database ({exc})"
                ) from exc

            if not saved:
                await _rollback_queue_state_locked()
                label = "queue and batch queue" if batches_modified else "queue"
                raise RuntimeError(
                    f"Backup restore failed: unable to persist {label} state to database"
                )

        # Non-queue config stores (presets, autorules, settings)
        presets_restored = 0
        autorules_restored = 0
        settings_applied: list[str] = []
        settings_ignored: list[str] = []

        def _apply_config_stores() -> None:
            nonlocal presets_restored, autorules_restored, settings_applied, settings_ignored
            if bundle.get("presets") is not None:
                presets_restored = _restore_presets(
                    bundle["presets"], mode=eff_mode, presets_path=presets_path, persist_db=persist_db
                )

            if bundle.get("autorules") is not None:
                autorules_restored = _restore_autorules(
                    bundle["autorules"], mode=eff_mode, autorules_path=autorules_path, persist_db=persist_db
                )

            if bundle.get("settings") is not None:
                settings_applied, settings_ignored = apply_settings_dict(bundle["settings"])
                if settings_applied:
                    if save_settings_store(path=settings_path, mirror=persist_db) is False:
                        raise RuntimeError("Settings persistence failed")

            if presets_restored is False or autorules_restored is False:
                raise RuntimeError("Configuration persistence failed")

        def _commit_config():
            if bundle.get("quarantine") is not None:
                rows = {} if eff_mode == "replace" else dict(_bot.quarantine)
                merged_q = {**bundle["quarantine"], **rows}
                if persist_db:
                    from bot.utils.quarantine_utils import commit

                    if commit(merged_q, mirror=True) is False:
                        raise RuntimeError("Quarantine persistence failed")
                else:
                    _bot.quarantine = merged_q
            _apply_config_stores()

            if persist_db and bundle.get("failed_jobs") is not None:
                if persist_failed_jobs() is False:
                    raise RuntimeError("Failed job persistence failed")


        if undo is not None:
            pending_acks: dict[str, int] = {}
            try:
                mirrors = []
                await file_io(db_utils.buffered_config_write, mirrors, _commit_config)
                if persist_db:
                    for payload, store in mirrors:
                        gen = db_utils.schedule_mongo_mirror(payload, store)
                        if db_utils.database and store in ("failed_jobs", "quarantine"):
                            if type(gen) is int and gen > 0:
                                pending_acks[store] = gen
                            else:
                                raise RuntimeError(f"MongoDB mirror unavailable for {store}")
                    if db_utils.database:
                        for req_store in prior_mirrors:
                            if req_store not in pending_acks or db_utils._has_unhydrated_mongo_keys(req_store):
                                raise RuntimeError(f"MongoDB mirror unavailable for {req_store}")
                    if pending_acks:
                        acked, failed_stores = await db_utils.await_mongo_mirror_acks(pending_acks)
                        if not acked:
                            raise RuntimeError(
                                f"MongoDB acknowledgement unconfirmed for {', '.join(sorted(set(failed_stores)))}"
                            )
            except BaseException as exc:
                async def rollback_restore():
                    # A failed acknowledgement may mean Mongo committed the
                    # import. Restore each scheduled critical store, even
                    # one whose initial write succeeded, as a new generation.
                    compensation: dict[str, int] = {}
                    unconfirmed = set()
                    try:
                        for store, gen in pending_acks.items():
                            restored_gen = db_utils.rollback_mongo_mirror(store, gen, prior_mirrors[store])
                            if restored_gen is None:
                                unconfirmed.add(store)
                            else:
                                compensation[store] = restored_gen
                        if compensation:
                            _, failed_stores = await db_utils.await_mongo_mirror_acks(compensation)
                            unconfirmed.update(failed_stores)
                            unconfirmed.update(
                                store for store, gen in compensation.items()
                                if not db_utils.mongo_mirror_generation_is_current_ack(store, gen)
                            )
                    finally:
                        try:
                            try:
                                await _rollback_queue_state_locked()
                            finally:
                                await file_io(undo)
                        finally:
                            if persist_db:
                                restored = await save2db_queue_and_batches() if batches_modified else await save2db()
                                if restored is False:
                                    raise RuntimeError("Could not persist backup rollback")
                    if unconfirmed:
                        raise RuntimeError("Backup rollback MongoDB acknowledgement unconfirmed")

                try:
                    # Queue persistence checks the *current task* owns the
                    # queue/batch locks. Run rollback here, not in a child task.
                    # file_io settles any cancelled thread writers before
                    # releasing ownership.
                    await rollback_restore()
                except BaseException as rollback_exc:
                    from bot.workers.auto import transcode

                    if not transcode.entime.ind_pause:
                        transcode.entime.pause_indefinitely()
                    LOGS.error("[backup] Owner action required: backup rollback unconfirmed; acquisition paused")
                    if isinstance(exc, asyncio.CancelledError):
                        raise exc from rollback_exc
                    raise
                raise
        if eff_mode == "replace":
            from bot.utils.queue_query import clear_queue_undo_snapshot
            clear_queue_undo_snapshot()
            retained = {m.get("web_subtitle") for m in meta_map.values()
                        if isinstance(m, dict) and isinstance(m.get("web_subtitle"), str)}
            obsolete = [
                old["web_subtitle"] for old in prev_meta.values()
                if isinstance(old, dict) and isinstance(old.get("web_subtitle"), str)
                and old["web_subtitle"] not in retained
            ]
            try:
                # This replacement has committed. Releasing queue ownership while
                # an unlink is in flight could delete a subsequent owner's file.
                # Settle the whole obsolete-file batch, even on cancellation.
                if obsolete:
                    await file_io(_remove_created, obsolete)
            finally:
                try:
                    from bot.workers.downloaders.dl_helpers import (
                        cancel_prefetch,
                        prefetch_manager,
                    )

                    if not protected_all:
                        cancel_prefetch(force=True)
                    else:
                        stale_prefetches = (
                            set(old_queue_keys)
                            | set(getattr(prefetch_manager, "ready", {}).keys())
                            | set(getattr(prefetch_manager, "in_flight", {}).keys())
                        )
                        for pqid in stale_prefetches:
                            if pqid not in protected_all:
                                cancel_prefetch(target_qid=pqid)
                except Exception:
                    pass

    return {
        "mode": eff_mode,
        "warnings": warnings,
        "queue_added": queue_added,
        "queue_skipped_qid": queue_skipped_qid,
        "queue_skipped_uid": queue_skipped_uid,
        "queue_total": queue_total,
        "batches_restored": batches_restored,
        "preserved_active": preserved_active,
        "preserved_in_flight": preserved_in_flight,
        "failed_jobs_restored": failed_restored,
        "presets_restored": presets_restored,
        "autorules_restored": autorules_restored,
        "settings_applied": settings_applied,
        "settings_ignored": settings_ignored,
    }


def format_backup_export_caption(payload: dict[str, Any]) -> str:
    """Format Telegram HTML caption for `/qexport` JSON document."""
    q_cnt = len(payload.get("queue") or [])
    fj_cnt = len(payload.get("failed_jobs") or [])
    pre_cnt = len((payload.get("presets") or {}).get("presets") or {})
    ar_cnt = len(payload.get("autorules") or [])
    set_cnt = len(payload.get("settings") or {})
    ver = int(payload.get("version") or BACKUP_SCHEMA_VERSION)
    warnings = list(payload.get("export_warnings") or [])
    warn_block = ""
    if warnings:
        shown = "".join(f"\n⚠️ {html_escape(str(w)[:140])}" for w in warnings[:3])
        extra = (
            f"\n<i>…and {len(warnings) - 3} more warning(s) in export_warnings.</i>"
            if len(warnings) > 3
            else ""
        )
        warn_block = f"\n<b>Export warnings ({len(warnings)}):</b>{shown}{extra}"
    return (
        f"<b>📦 Portable Queue &amp; Config Backup</b> (<code>v{ver}</code>)\n"
        f"• <b>Queue:</b> <code>{q_cnt}</code> | <b>Failed:</b> <code>{fj_cnt}</code>\n"
        f"• <b>Custom Presets:</b> <code>{pre_cnt}</code> | <b>Auto-Rules:</b> <code>{ar_cnt}</code> | "
        f"<b>Settings:</b> <code>{set_cnt}</code>\n"
        f"<i>Reply to this file with <code>/qimport merge</code> or <code>/qimport replace</code> to restore.</i>"
        f"{warn_block}"
    )


def format_backup_restore_html(summary: dict[str, Any]) -> str:
    """Format Telegram HTML summary report for `/qimport` completion."""
    mode = html_escape(str(summary.get("mode") or "merge"))
    skipped_total = int(summary.get("queue_skipped_qid", 0)) + int(summary.get("queue_skipped_uid", 0))
    dup_note = (
        f" (skipped dupes: <code>{summary.get('queue_skipped_qid', 0)}</code> qid, "
        f"<code>{summary.get('queue_skipped_uid', 0)}</code> uid)"
        if skipped_total > 0
        else ""
    )
    active_note = "\n• <i>Active running job at slot #0 was preserved.</i>" if summary.get("preserved_active") else ""
    return (
        f"<b>✅ Backup Import Complete</b> (<code>{mode}</code>)\n"
        f"• <b>Queue Restored:</b> <code>+{summary.get('queue_added', 0)}</code> "
        f"(total: <code>{summary.get('queue_total', 0)}</code>){dup_note}\n"
        f"• <b>Failed Jobs:</b> <code>{summary.get('failed_jobs_restored', 0)}</code> | "
        f"<b>Presets:</b> <code>{summary.get('presets_restored', 0)}</code> | "
        f"<b>Auto-Rules:</b> <code>{summary.get('autorules_restored', 0)}</code>\n"
        f"• <b>Settings Applied:</b> <code>{len(summary.get('settings_applied') or [])}</code>"
        f"{active_note}"
        + "".join(f"\n⚠️ {html_escape(w)}" for w in summary.get("warnings", [])[:5])
    )


def _config_undo(bundle, presets_path, autorules_path, settings_path):
    from pathlib import Path

    from bot.utils import autorule_utils, preset_utils, quarantine_utils, watermark_utils
    from bot.workers.auto import transcode
    from bot.workers.handlers import settings

    paths = {
        "presets": presets_path or preset_utils.PRESETS_FILE,
        "autorules": autorules_path or autorule_utils.AUTORULES_FILE,
        "settings": settings_path or settings.SETTINGS_FILE,
        "quarantine": quarantine_utils.STORE,
        "failed_jobs": transcode.FAILED_JOBS_FILE,
        "watermark": watermark_utils.WATERMARK_FILE,
    }
    files = {}
    for section, path in paths.items():
        if bundle.get(section) is not None:
            file = Path(path)
            files[file] = file.read_text(encoding="utf8") if file.exists() else None
    previous = settings.snapshot_runtime_settings() if bundle.get("settings") else {}
    quarantine = dict(_bot.quarantine) if isinstance(getattr(_bot, "quarantine", None), dict) else {}
    q_rev = quarantine_utils.queue_revision()
    q_existed = quarantine_utils.STORE.exists()
    failed_jobs = list(_bot.failed_jobs) if isinstance(getattr(_bot, "failed_jobs", None), list) else []

    def undo():
        if bundle.get("quarantine") is not None and (
            quarantine_utils.queue_revision() != q_rev or _bot.quarantine != quarantine
        ):
            if not quarantine_utils.restore_snapshot(quarantine, q_rev, store_existed=q_existed):
                raise RuntimeError("Could not restore quarantine snapshot")
        if bundle.get("failed_jobs") is not None and isinstance(getattr(_bot, "failed_jobs", None), list):
            _bot.failed_jobs[:] = failed_jobs
        if previous:
            current = settings.snapshot_runtime_settings()
            settings.apply_settings_dict({k: v for k, v in previous.items() if current.get(k) != v})
        for file, value in files.items():
            if value is None:
                file.unlink(missing_ok=True)
            elif not file.exists() or file.read_text(encoding="utf8") != value:
                atomic_write_text(str(file), value)

    undo.mirror_before = {
        section: files.get(Path(path))
        for section, path in paths.items()
        if section in ("failed_jobs", "quarantine") and bundle.get(section) is not None
    }
    return undo


async def _prior_mongo_config_payload(db_utils, undo, section):
    if not db_utils.is_mongo_store_active() or db_utils._has_unhydrated_mongo_keys(section):
        raise RuntimeError(f"Cannot establish previous MongoDB state for {section}")
    prior_payload = undo.mirror_before.get(section)
    if prior_payload is None:
        default = "[]" if section == "failed_jobs" else "{}"
        prior_payload = await asyncio.to_thread(db_utils.read_mongo_store, section, default)
    expected = list if section == "failed_jobs" else dict
    if not isinstance(prior_payload, str) or not isinstance(json.loads(prior_payload), expected):
        raise RuntimeError(f"Cannot establish previous MongoDB state for {section}")
    return prior_payload


async def change_config(section, operation, *args, **kwargs):
    """Serialize dashboard file writes with restore and settle the thread before undo."""
    async with config_lock:
        return await change_config_locked(section, operation, *args, **kwargs)


async def change_config_locked(section, operation, *args, **kwargs):
    """For multi-store transactions that already hold config_lock."""
    undo = await asyncio.to_thread(_config_undo, {section: True}, None, None, None)
    from bot.utils import db_utils

    prior_payload = None
    if db_utils.database and section in ("failed_jobs", "quarantine"):
        prior_payload = undo.mirror_before.get(section)
        if prior_payload is None:
            # A missing local file is not evidence that Mongo is empty.
            if not db_utils.is_mongo_store_active() or db_utils._has_unhydrated_mongo_keys(section):
                raise RuntimeError(f"Cannot establish previous MongoDB state for {section}")
            default = "[]" if section == "failed_jobs" else "{}"
            prior_payload = await asyncio.to_thread(db_utils.read_mongo_store, section, default)
        expected = list if section == "failed_jobs" else dict
        if not isinstance(prior_payload, str) or not isinstance(json.loads(prior_payload), expected):
            raise RuntimeError(f"Cannot establish previous MongoDB state for {section}")

    mirrors = []
    scheduled_gens: dict[str, int] = {}
    writer = asyncio.create_task(asyncio.to_thread(db_utils.buffered_config_write, mirrors, operation, *args, **kwargs))
    try:
        result = await asyncio.shield(writer)
        if result is False:
            raise RuntimeError("Configuration persistence failed")
        pending_acks: dict[str, int] = {}
        for payload, store in mirrors:
            gen = db_utils.schedule_mongo_mirror(payload, store)
            if type(gen) is int and gen > 0:
                scheduled_gens[store] = gen
            if db_utils.database and store in ("failed_jobs", "quarantine"):
                if type(gen) is int and gen > 0:
                    pending_acks[store] = gen
                else:
                    raise RuntimeError(f"MongoDB mirror unavailable for {store}")
        if pending_acks:
            acked, failed_stores = await db_utils.await_mongo_mirror_acks(pending_acks)
            if not acked:
                raise RuntimeError(
                    f"MongoDB acknowledgement unconfirmed for {', '.join(sorted(set(failed_stores)))}"
                )
        return result
    except BaseException as exc:
        try:
            await asyncio.gather(writer, return_exceptions=True)
            await asyncio.to_thread(undo)
            if prior_payload is not None and section in scheduled_gens:
                # A committed removal may have lost its acknowledgement.
                # Do not let a replay caller discard the already-durable
                # queue insertion until restoration of the old receipt is
                # itself acknowledged.
                compensation = db_utils.rollback_mongo_mirror(
                    section, scheduled_gens[section], prior_payload
                )
                if (
                    compensation is None
                    or not await db_utils.await_mongo_mirror_ack(section, compensation)
                    or not db_utils.mongo_mirror_generation_is_current_ack(section, compensation)
                ):
                    exc.config_rollback_unconfirmed = True
        except BaseException as rollback_exc:
            if section in ("failed_jobs", "quarantine"):
                rollback_exc.config_rollback_unconfirmed = True
            raise
        raise


def _collect_subtitle_preview_warnings(subtitle_jobs, embedded, export_warnings):
    warnings = list(export_warnings or [])
    seen = set(warnings)
    for qid, meta in (subtitle_jobs or {}).items():
        path = meta.get("web_subtitle")
        try:
            if not isinstance(path, str) or meta.get("subtitle_mode") not in ("softsub", "hardsub"):
                raise ValueError("invalid subtitle reference or mode")
            target = Path(web_subs.checked(path))
            if path not in embedded and not target.is_file():
                msg = (
                    f"Job {qid!r}: uploaded subtitle {path!r} is not embedded "
                    "in backup and missing on disk."
                )
                if msg not in seen:
                    warnings.append(msg)
                    seen.add(msg)
        except ValueError:
            msg = f"Job {qid!r}: missing or unsafe uploaded subtitle reference ({path!r})."
            if msg not in seen:
                warnings.append(msg)
                seen.add(msg)
    return warnings


def _preview_diff(bundle, mode, queue, batches, final_queue, final_batches, protected,
                  num_queue, num_batches, presets_path, autorules_path,
                  subtitle_jobs=None, extra_warnings=None):
    from bot.utils import autorule_utils, preset_utils
    from bot.workers.handlers import settings

    replace = mode == "replace"

    def counts(total, accepted, matched=0, removed=0):
        return dict(added=accepted - matched, replaced=matched, skipped=total - accepted, removed=removed)

    def jobs(key, old, final, accepted):
        matched = len((set(old) & final) - protected) if replace else 0
        return counts(len(bundle.get(key) or []), accepted, min(accepted, matched), len(set(old) - final))

    custom, _ = preset_utils._read_raw_store(presets_path)
    incoming = (bundle.get("presets") or {}).get("presets", {})
    names = set()
    for key, value in incoming.items():
        command = value.get("command") if isinstance(value, dict) else value
        if isinstance(command, str) and command.strip():
            try:
                names.add(preset_utils.normalize_preset_name(key))
            except ValueError:
                continue
    rules = bundle.get("autorules") or []
    existing = {_autorule_semantic_key(r) for r in _load_autorules_raw(autorules_path)}
    valid = [_autorule_semantic_key(r) for item in rules if (r := autorule_utils._normalize_loaded_rule(item))]
    wanted = bundle.get("settings") or {}
    known = wanted.keys() & settings.ALLOWLISTED_SETTING_KEYS
    preview = {
        "queue": jobs("queue", queue, final_queue, num_queue),
        "batches": jobs("batch_queue", batches, final_batches, num_batches),
        "presets": counts(len(incoming), len(names), len(names & custom.keys()),
                          len(custom.keys() - names) if replace and bundle.get("presets") is not None else 0),
        "autorules": counts(len(rules), len(valid) if replace else len(set(valid) - existing),
                            len(set(valid) & existing) if replace else 0,
                            len(existing - set(valid)) if replace and bundle.get("autorules") is not None else 0),
        "settings": counts(len(wanted), len(known), len(known)),
    }
    warnings = _collect_subtitle_preview_warnings(
        subtitle_jobs,
        bundle.get("web_subtitles") or {},
        bundle.get("export_warnings") or [],
    )
    for warn in (extra_warnings or ()):
        if warn and warn not in warnings:
            warnings.append(warn)
    if warnings:
        preview["warnings"] = warnings
    return preview


async def preview_portable_backup(bundle, *, mode="merge"):
    return await restore_backup_payload(bundle, mode=mode, dry_run=True)


async def restore_portable_backup(bundle, *, mode="merge", confirm_empty=False):
    return await restore_backup_payload(bundle, mode=mode, confirm_empty=confirm_empty)
