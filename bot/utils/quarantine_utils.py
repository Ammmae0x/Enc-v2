"""Durable permanent failure counters and replayable quarantined entries."""

import hashlib
import json
import logging
from pathlib import Path

from bot.config import _bot
from bot.utils.bot_utils import atomic_write_text

STORE = Path(".quarantine.json")
LOG = logging.getLogger(__name__)


def key(qid):
    return hashlib.sha256(json.dumps(qid).encode()).hexdigest()[:12]


def validate(rows):
    from bot.utils.backup_utils import _decode_and_validate_qid, _restore_queue_entry

    if not isinstance(rows, dict):
        raise TypeError("Invalid quarantine store")
    for token, row in rows.items():
        if (
            not isinstance(row, dict)
            or not isinstance(row.get("count"), int)
            or row["count"] < 1
        ):
            raise ValueError("Invalid failure count")
        record = row.get("record") or {}
        if (
            not isinstance(record, dict)
            or not isinstance(record.get("name"), str)
            or not isinstance(record.get("reason"), str)
        ):
            raise TypeError("Invalid quarantine record")
        valid, qid = _decode_and_validate_qid(
            record.get("queue_id"), record.get("queue_id_is_tuple", False)
        )
        if not valid or key(qid) != token or not isinstance(row.get("held"), bool):
            raise ValueError("Invalid quarantine identity")
        if record.get("job_entry") and not _restore_queue_entry(record["job_entry"]):
            raise ValueError("Invalid quarantine snapshot")
    return rows


def load():
    if STORE.is_file():
        _bot.quarantine = validate(json.loads(STORE.read_text(encoding="utf-8")))


def commit(rows, mirror=True):
    payload = json.dumps(rows, ensure_ascii=False)
    atomic_write_text(str(STORE), payload + "\n")
    _bot.quarantine = rows
    if mirror:
        from bot.utils.db_utils import schedule_mongo_mirror

        schedule_mongo_mirror(payload, "quarantine")


def record(item):
    from bot.workers.auto.transcode import _serialize_failed_job_record

    reason = item["reason"].casefold()
    if any(
        word in reason
        for word in (
            "disk full",
            "no space left",
            "permission denied",
            "timeout",
            "timed out",
            "out of memory",
            "sigkill",
        )
    ):
        return False
    if item["is_transient"] or item["err_type"] in (
        "CANCELLED",
        "SHUTDOWN",
        "BLOAT_GUARD",
    ):
        return False
    if item["category"] != "CORRUPT_MEDIA" and not any(
        x in item["reason"].lower()
        for x in (
            "unsupported codec",
            "incompatible stream",
            "incomplete mp4",
            "unsupported format",
        )
    ):
        return False
    k = key(item["queue_id"])
    rows = dict(_bot.quarantine)
    count = rows.get(k, {}).get("count", 0) + 1
    held = count >= _bot.quarantine_max_failures
    rows[k] = {
        "count": count,
        "held": held,
        "record": _serialize_failed_job_record(item),
    }
    try:
        commit(rows)
    except OSError:
        LOG.exception("Quarantine unavailable, retaining ordinary failure")
        return False
    return held


def success(qid):
    if not _bot.quarantine:
        return
    token = key(qid)
    if token in _bot.quarantine:
        try:
            commit({k: v for k, v in _bot.quarantine.items() if k != token})
        except OSError:
            LOG.exception("Could not reset quarantine counter")


async def command(tokens):
    from bot import queue_lock
    from bot.utils.db_utils import save2db
    from bot.workers.auto.transcode import _deserialize_failed_job_record
    from bot.workers.handlers.queue import (
        _insert_queue_item_with_priority,
        sync_active_queue_uids,
    )

    held = {k: v for k, v in _bot.quarantine.items() if v["held"]}
    if tokens[0] == "quarantine" and tokens[1:2] != ["clear"]:
        page = (
            max(1, int(tokens[1]))
            if len(tokens) > 1 and tokens[1].isdigit() and len(tokens[1]) < 8
            else 1
        )
        rows = list(held.items())[(page - 1) * 8 : page * 8]
        return "\n".join(
            [f"Quarantine · {len(held)} jobs · page {page}"]
            + [
                f"{k} ×{v['count']} {v['record']['name'][:65]} — {v['record']['reason'][:180]}"
                for k, v in rows
            ]
        )
    clear = tokens[0] == "quarantine"
    target = next(iter(tokens[2:] if clear else tokens[1:]), None)
    selected = {k: v for k, v in held.items() if target in (k, "all")}
    if not selected:
        return "Specify a quarantined ID or all."
    if clear:
        if target == "all" and tokens[3:] != ["confirm"]:
            return "Confirm with /failed quarantine clear all confirm"
        commit({k: v for k, v in _bot.quarantine.items() if k not in selected})
        return f"Cleared {len(selected)} quarantined jobs."
    queued = []
    async with queue_lock:
        for token, row in selected.items():
            item = _deserialize_failed_job_record(row["record"])
            qid = item["queue_id"]
            if not item["job_entry"]:
                continue
            if qid in _bot.queue:
                # Recover a replay interrupted after queue insertion but before commit.
                if _bot.queue[qid][0] == item["job_entry"][0]:
                    queued.append(token)
                continue
            meta = dict(item["queue_meta"] or {})
            _bot.queue_meta[qid] = meta
            _insert_queue_item_with_priority(
                _bot.queue,
                qid,
                item["job_entry"],
                meta.get("priority", 1),
                _bot.queue_meta,
            )
            queued.append(token)
        sync_active_queue_uids()
    if queued:
        if not await save2db():
            return (
                "Queue save failed. Quarantine records retained. Retry /failed replay."
            )
        updated = dict(_bot.quarantine)
        for token in queued:
            if updated.get(token) is selected[token]:
                updated[token] = dict(selected[token], held=False)
        commit(updated)
    return f"Requeued {len(queued)} quarantined jobs."
