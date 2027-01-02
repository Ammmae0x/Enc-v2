"""Durable permanent failure counters and replayable quarantined entries."""

import asyncio
import hashlib
import json
import logging
import secrets
import time
from pathlib import Path

from bot.config import _bot
from bot.utils.bot_utils import atomic_write_text

STORE = Path(".quarantine.json")
LOG = logging.getLogger(__name__)
_queue_revision = 0


def queue_revision():
    return _queue_revision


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
        if record.get("job_entry"):
            restored_e = _restore_queue_entry(record["job_entry"])
            if not restored_e:
                raise ValueError("Invalid quarantine snapshot")
            try:
                is_url = bool(restored_e[2][4][0])
                raw_u = str(restored_e[2][4][1] or "").strip() if is_url else ""
            except (TypeError, IndexError):
                raw_u = ""
            if raw_u and not raw_u.lower().startswith(("http://", "https://", "magnet:")):
                raise ValueError("Disallowed URL scheme in quarantine snapshot")
    return rows


def load():
    if STORE.is_file():
        _bot.quarantine = validate(json.loads(STORE.read_text(encoding="utf-8")))


def commit(rows, mirror=True):
    global _queue_revision
    payload = json.dumps(rows, ensure_ascii=False)
    if atomic_write_text(str(STORE), payload + "\n") is False:
        raise OSError("Quarantine persistence failed")
    _bot.quarantine = rows
    _queue_revision += 1
    if mirror:
        from bot.utils.db_utils import schedule_mongo_mirror

        schedule_mongo_mirror(payload, "quarantine")


def restore_snapshot(rows, revision, *, store_existed=True):
    """Best-effort rollback of a quarantine commit when a paired failure write aborts."""
    global _queue_revision
    try:
        if store_existed:
            payload = json.dumps(rows, ensure_ascii=False)
            if atomic_write_text(str(STORE), payload + "\n") is False:
                LOG.error("Quarantine rollback write failed; on-disk state retained")
                return False
        else:
            STORE.unlink(missing_ok=True)
    except OSError:
        LOG.exception("Quarantine rollback write failed; on-disk state retained")
        return False
    _bot.quarantine = rows
    _queue_revision = revision
    return True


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


async def record_success(qid):
    from bot.utils.backup_utils import change_config

    if _bot.quarantine:
        try:
            await change_config("quarantine", success, qid)
        except Exception as exc:
            LOG.warning("Could not persist quarantine success reset: %s", exc)


def error_group(record):
    from bot.utils.download_errors import legacy_unconfirmed_gone

    if legacy_unconfirmed_gone(record) or record.get("recovery_category") == "source_review":
        return "Source Review"
    text = " ".join(
        str(record.get(k, "")) for k in ("reason", "category", "err_type", "recovery_category", "error_category")
    ).lower()
    for label, markers in (
        ("OOM", ("oom", "out of memory", "sigkill")),
        (
            "Sanity Gate",
            (
                "sanity",
                "duration mismatch",
                "missing expected audio",
                "no video frames",
            ),
        ),
        (
            "Auth / Access",
            ("auth_or_policy", "cookie, login", "http 401", "authentication required", "authorization_required"),
        ),
        (
            "DRM / Geo / Challenge",
            ("drm-protected", "geo-blocked", "javascript/anti-bot challenge", "turnstile", "captcha"),
        ),
        ("Rate Limit", ("rate_limited", "cdn_rate_limit", "too many requests", "http 429", "cooling down")),
        ("TLS / Cert", ("tls_error", "certificate verify", "sslerror")),
        ("Corrupt", ("corrupt", "invalid data", "moov atom")),
        ("Missing / 404", ("permanent_source_gone", "expired_or_404", "404", "410", "deleted", "not found")),
        ("Network / Timeout", ("transient_network", "timed out", "timeout", "stalled", "connection reset")),
        (
            "Incompatible Stream",
            ("unsupported", "codec_config", "incompatible", "could not find tag"),
        ),
        ("Storage", ("enospc", "disk full", "disk_pressure")),
    ):
        if any(marker in text for marker in markers):
            return label
    return "Other"


def held_rows():
    return {k: v for k, v in _bot.quarantine.items() if v["held"]}


def held_count():
    """Count held jobs without allocating a transient dictionary of rows."""
    return sum(1 for row in _bot.quarantine.values() if row["held"])


_pending_clear = {}


def revision(held):
    digest = hashlib.sha256()
    for key, row in held.items():
        digest.update(f"{key}:{row['count']}:{id(row)}".encode())
    return digest.hexdigest()[:16]


async def panel(page=1, confirm=False):
    from bot.utils.ui_utils import html_escape, ui_button
    from bot.workers.auto.transcode_retry import is_source_access_blocked

    held = held_rows()
    pages = max(1, (len(held) + 7) // 8)
    page = max(1, min(pages, page))
    rev = revision(held)

    def button(label, action, target="-", number=page):
        return ui_button(label, data=f"flex_q_{action}_{target}_{number}_{rev}")

    if confirm:
        token = secrets.token_hex(6)
        if len(_pending_clear) >= 32:
            _pending_clear.pop(next(iter(_pending_clear)))
        _pending_clear[token] = (rev, time.monotonic() + 60)
        return f"Drop all {len(held)} quarantined jobs?", [
            [
                button("Confirm Clear All", "confirm", token),
                button("Cancel", "cancel", token),
            ]
        ]
    text = await command(["quarantine", str(page)])
    blocked = {token for token, row in held.items() if is_source_access_blocked(row["record"])}
    eligible = len(held) - len(blocked)
    if blocked:
        text += f"\nSource-access blocked: {len(blocked)} · retained; replay unavailable."
    buttons = []
    for token in list(held)[(page - 1) * 8 : page * 8]:
        if token in blocked:
            buttons.append([button(f"Drop {token}", "drop", token)])
        else:
            buttons.append([button(f"Replay {token}", "replay", token), button("Drop", "drop", token)])
    if pages > 1:
        buttons.append(
            [
                button(label, "page", number=n)
                for label, n in (("‹ Prev", page - 1), ("Next ›", page + 1))
                if 1 <= n <= pages
            ]
        )
    if held:
        bulk = []
        if eligible:
            bulk.append(button(f"Replay Eligible ({eligible})" if blocked else "Replay All", "all"))
        bulk.append(button("Clear All", "clear"))
        buttons.append(bulk)
    return html_escape(text), buttons


async def panel_action(data):
    _, _, action, target, number, rev = data.split("_")
    held = held_rows()
    if rev != revision(held):
        return "Queue changed. Refreshed.", await panel()
    page = int(number)
    if action in ("confirm", "cancel"):
        expected, expiry = _pending_clear.pop(target, (None, 0))
        if action == "cancel":
            return "Cancelled", await panel(page)
        if expected != rev or time.monotonic() > expiry:
            return "Confirmation expired", await panel(page)
    if action in ("page", "clear"):
        return "Quarantine", await panel(page, action == "clear")
    if action in ("drop", "replay") and target in held:
        tokens = (
            ["replay", target]
            if action == "replay"
            else ["quarantine", "clear", target]
        )
    elif action in ("all", "confirm"):
        tokens = (
            ["replay", "all"]
            if action == "all"
            else ["quarantine", "clear", "all", "confirm"]
        )
    else:
        raise ValueError("Unknown quarantine action")
    return await command(tokens), await panel(page)


async def command(tokens):
    from bot import batch_lock, config_lock, queue_lock

    async with queue_lock, batch_lock, config_lock:
        return await _command_locked(tokens)


async def _command_locked(tokens):
    from bot.utils.backup_utils import _decode_and_validate_qid, change_config_locked
    from bot.utils.batch_utils import retry_needs_batch_selection
    from bot.utils.queue_utils import (
        RETRY_SETTLEMENT_WARNING, QueueSnapshot, preserve_retry_after_unconfirmed_rollback,
    )
    from bot.utils.db_utils import save2db, save2db_queue_and_batches
    from bot.workers.auto.transcode import _deserialize_failed_job_record
    from bot.workers.auto.transcode_retry import is_source_access_blocked
    from bot.workers.handlers.queue import (
        _insert_queue_item_with_priority,
        sync_active_queue_uids,
    )

    held = held_rows()
    if tokens[0] == "quarantine" and tokens[1:2] != ["clear"]:
        page = (
            max(1, int(tokens[1]))
            if len(tokens) > 1 and tokens[1].isdigit() and len(tokens[1]) < 8
            else 1
        )
        from collections import Counter

        counts = Counter(error_group(row["record"]) for row in held.values())
        summary = " · ".join(f"{key} {value}" for key, value in counts.items())
        rows = list(held.items())[(page - 1) * 8 : page * 8]
        return "\n".join(
            [f"Quarantine · {len(held)} jobs · page {page}", summary]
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
        # Keep the hold in place until any stranded queue entry is durably removed.
        stranded_qids = []
        from bot.utils.queue_utils import get_protected_qids

        protected_qids = get_protected_qids()
        for row in selected.values():
            rec = row.get("record") or {}
            valid, qid = _decode_and_validate_qid(
                rec.get("queue_id"), rec.get("queue_id_is_tuple", False)
            )
            if valid and qid in protected_qids:
                return "Cannot clear an active or in-flight quarantined job. Wait for it to finish."
            if valid and qid in _bot.queue:
                stranded_qids.append(qid)

        before = QueueSnapshot(batches=True) if stranded_qids else None
        if before is not None:
            for qid in stranded_qids:
                _bot.queue.pop(qid, None)
                _bot.queue_meta.pop(qid, None)
                _bot.batch_queue.pop(qid, None)
            if not await before.persist(save2db_queue_and_batches, finalize_removals=False):
                return "Queue save failed. Quarantine records retained; retry clear."

        try:
            await change_config_locked(
                "quarantine", commit, {k: v for k, v in _bot.quarantine.items() if k not in selected}
            )
        except BaseException:
            if before is not None:
                before.restore()
                if await save2db_queue_and_batches() is False:
                    raise RuntimeError("Could not persist quarantine clear rollback")
            raise

        if before is not None:
            sync_active_queue_uids()
            await before.publish_removals()
        return f"Cleared {len(selected)} quarantined jobs."
    from bot.utils.queue_utils import get_protected_qids

    protected_qids = get_protected_qids()
    seen_uids = {
        str(m.get("file_unique_id") or "").strip()
        for m in (_bot.queue_meta or {}).values()
        if isinstance(m, dict) and str(m.get("file_unique_id") or "").strip()
    }
    queued = []
    skipped_batch = 0
    skipped_access = 0
    before = QueueSnapshot()
    for token, row in selected.items():
        item = _deserialize_failed_job_record(row["record"])
        if is_source_access_blocked(item):
            skipped_access += 1
            continue
        qid = item["queue_id"]
        if not item["job_entry"]:
            continue
        job_entry = item["job_entry"]
        if retry_needs_batch_selection(qid, job_entry):
            skipped_batch += 1
            continue
        if qid in _bot.queue:
            # Recover a replay interrupted after queue insertion but before commit.
            if _bot.queue[qid][0] == job_entry[0]:
                queued.append(token)
            continue
        qmeta = item.get("queue_meta")
        uid = str(qmeta.get("file_unique_id") or "").strip() if isinstance(qmeta, dict) else ""
        is_force_dup = isinstance(qmeta, dict) and qmeta.get("force_dup") is True
        if qid in protected_qids or (uid and uid in seen_uids and not is_force_dup):
            continue
        from bot.utils.web_subs import retry_metadata
        meta = await asyncio.to_thread(retry_metadata, item["queue_meta"])
        for stale_key in ("retry", "skip", "retry_crf", "target_size", "target_size_bytes"):
            meta.pop(stale_key, None)
        _bot.queue_meta[qid] = meta
        _insert_queue_item_with_priority(
            _bot.queue,
            qid,
            job_entry,
            meta.get("priority", 1),
            _bot.queue_meta,
        )
        if uid:
            seen_uids.add(uid)
        queued.append(token)
    if queued:
        if not await before.persist(save2db):
            return (
                "Queue save failed. Quarantine records retained. Retry /failed replay."
            )
        updated = dict(_bot.quarantine)
        for token in queued:
            if updated.get(token) is selected[token]:
                updated[token] = dict(selected[token], held=False)
        try:
            await change_config_locked("quarantine", commit, updated)
        except BaseException as exc:
            if getattr(exc, "config_rollback_unconfirmed", False):
                preserve_retry_after_unconfirmed_rollback()
                if not isinstance(exc, Exception):
                    raise
                return RETRY_SETTLEMENT_WARNING
            before.restore()
            if await save2db() is False:
                raise RuntimeError("Could not persist replay rollback")
            raise
        sync_active_queue_uids()
    if skipped_batch and not queued and not skipped_access:
        return f"Skipped {skipped_batch} batch job(s) without pending file selections. Re-add the torrent to select files."
    msg = f"Requeued {len(queued)} quarantined jobs."
    if skipped_batch:
        msg += f" Skipped {skipped_batch} batch job(s) without pending file selections. Re-add the torrent to select files."
    if skipped_access:
        msg += f" Skipped {skipped_access} source-access blocked job(s); records retained. Add an authorized public replacement or local file."
    return msg
