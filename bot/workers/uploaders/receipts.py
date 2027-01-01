"""Persist delivery intent and acknowledgements with the active queue row."""

import hashlib
import json

from bot import bot_id, queue_lock
from bot.config import _bot, conf

_FIELD = "delivery_receipts_v1"
_MAX_RECEIPTS = 64
_MAX_MESSAGES = 128
_RECIPE_METADATA = (
    "audio_map", "sub_map", "web_subtitle", "subtitle_mode", "auto_sub_mode",
    "auto_sub_profile", "preset", "target_size", "tonemap", "autocrop", "norm",
    "hardsub", "watermark", "ladder", "spoiler",
)


class DeliverySettlementError(RuntimeError):
    """Delivery needs another attempt or operator reconciliation."""


def has_receipt_state(meta):
    """Keep any recovery-owned row out of duplicate removal until settled."""
    return isinstance(meta, dict) and bool(meta.get(_FIELD))


def needs_reconciliation(meta):
    receipts = meta.get(_FIELD) if isinstance(meta, dict) else None
    return isinstance(receipts, dict) and any(
        isinstance(row, dict) and row.get("pending") is True for row in receipts.values()
    )


def remove_finished_selection(meta, selection):
    """Discard certificates only once this batch file is durably marked done."""
    rows = meta.get(_FIELD)
    if isinstance(rows, dict):
        remaining = {
            key: row for key, row in rows.items()
            if not isinstance(row, dict) or row.get("selection") != selection
        }
        if remaining:
            meta[_FIELD] = remaining
        else:
            meta.pop(_FIELD, None)


def normalize_split_parts(parts):
    """Normalize persisted split part maps (JSON coerces int keys to str)."""
    if not isinstance(parts, dict):
        return {}
    normalized = {}
    for raw_idx, msg_id in parts.items():
        if type(raw_idx) is int and raw_idx > 0:
            normalized[raw_idx] = msg_id
        elif isinstance(raw_idx, str) and raw_idx.isascii() and raw_idx.isdigit():
            idx = int(raw_idx)
            if idx > 0:
                normalized[idx] = msg_id
    return normalized


class DeliveryReceipts:
    def __init__(self, qid, recipe, pass_index, selection, *, rung=None):
        self.qid = qid
        self.recipe = recipe
        self.pass_index = pass_index
        self.selection = selection
        self.rung = rung

    def _key(self, destination, chat_id):
        if destination == "telegram":
            endpoint = [bot_id, chat_id]
        else:
            # Bind to the account and folder without storing the credential.
            endpoint = [getattr(conf, "TURBO_API_KEY", None), getattr(conf, "TURBO_FOLDER_ID", None)]
        row = _bot.queue.get(self.qid)
        source = None
        if row is not None:
            try:
                source = row[2][4][1]
            except (IndexError, KeyError, TypeError):
                pass
        meta = _bot.queue_meta.get(self.qid)
        options = [meta.get(k) for k in _RECIPE_METADATA] if isinstance(meta, dict) else []
        scope = [self.qid, source, self.recipe, options, self.pass_index,
                 self.selection, self.rung, destination, endpoint]
        return hashlib.sha256(json.dumps(scope, default=str).encode()).hexdigest()

    def _enabled(self):
        return self.qid is not None and self.qid in _bot.queue and bool(self.recipe)

    def _records(self):
        meta = _bot.queue_meta.get(self.qid)
        rows = meta.get(_FIELD) if isinstance(meta, dict) else None
        return rows if isinstance(rows, dict) else {}

    def has_records(self):
        return self._enabled() and bool(self._records())

    def confirmed(self, destination, chat_id):
        if not self._enabled():
            return None
        row = self._records().get(self._key(destination, chat_id))
        return row if isinstance(row, dict) and row.get("pending") is False and "split" not in row else None

    def split_checkpoint(self, chat_id):
        if not self._enabled():
            return None
        row = self._records().get(self._key("telegram", chat_id))
        split = row.get("split") if isinstance(row, dict) else None
        if not isinstance(split, dict):
            return None
        return {**split, "parts": normalize_split_parts(split.get("parts"))}

    async def _write(self, destination, chat_id, receipt, *, start=False, preserve_split=False):
        from bot.utils.db_utils import save2db
        from bot.utils.queue_utils import persist_queue_metadata_locked

        async with queue_lock:
            if not self._enabled():
                return
            meta = dict(_bot.queue_meta.get(self.qid) or {})
            rows = dict(self._records())
            key = self._key(destination, chat_id)
            previous = rows.get(key) or {}
            split = previous.get("split")
            if start and previous and (previous.get("pending") is not False or not split):
                raise DeliverySettlementError("Delivery already recorded or awaiting reconciliation")
            if split and preserve_split:
                if receipt is None:
                    receipt = {"pending": False, "selection": self.selection, "destination": destination}
                receipt = {**receipt, "split": split}
            if receipt is None:
                rows.pop(key, None)
            else:
                if key not in rows and len(rows) >= _MAX_RECEIPTS:
                    raise DeliverySettlementError("Delivery receipt limit reached")
                rows[key] = receipt
            if rows:
                meta[_FIELD] = rows
            else:
                meta.pop(_FIELD, None)
            try:
                saved = await persist_queue_metadata_locked(self.qid, meta, save2db)
            except Exception as exc:
                raise DeliverySettlementError("Delivery receipt write awaiting settlement") from exc
            if not saved:
                raise DeliverySettlementError("Delivery receipt write failed")

    async def begin(self, destination, chat_id):
        await self._write(
            destination, chat_id,
            {"pending": True, "selection": self.selection, "destination": destination},
            start=True, preserve_split=True,
        )

    async def record_split(self, chat_id, fingerprint, count, completed):
        await self._write("telegram", chat_id, {
            "pending": True,
            "selection": self.selection,
            "destination": "telegram",
            "split": {"fingerprint": list(fingerprint), "count": count, "parts": dict(completed)},
        })

    async def finish(self, destination, chat_id, result):
        if result.receipt_unconfirmed:
            return
        receipt = None
        if result.success:
            messages = result.messages or ([result.message] if result.message else [])
            ids = list(result.message_ids[:_MAX_MESSAGES])
            if not ids:
                ids = [
                    mid for message in messages[:_MAX_MESSAGES]
                    if type(mid := getattr(message, "id", None)) is int
                ]
            receipt = {
                "pending": False,
                "selection": self.selection,
                "message_ids": ids,
                "part_count": result.part_count,
                "video_id": str(result.video_id)[:256] if result.video_id else None,
                "slug": str(result.slug)[:256] if result.slug else None,
            }
            if destination == "telegram":
                from bot.utils.history_utils import telegram_delivered_output_uid

                output_uid = telegram_delivered_output_uid(result)
                if output_uid:
                    receipt["output_file_unique_id"] = output_uid
        await self._write(destination, chat_id, receipt, preserve_split=not result.success)


async def reconcile_for_owner(job_id, payload, identity):
    """Review a job's outstanding receipts or authorize retry of one verified missing send."""
    from aiohttp import web

    from bot.utils.db_utils import save2db
    from bot.utils.queue_utils import get_protected_qids, persist_queue_metadata_locked
    from bot.workers.auto import job_control

    action = payload.get("action")
    if action not in ("review", "retry"):
        raise web.HTTPBadRequest()
    async with queue_lock:
        qid = next((key for key in _bot.queue if identity(key) == job_id), None)
        if qid is None:
            raise web.HTTPNotFound()
        meta = dict(_bot.queue_meta.get(qid) or {})
        rows = dict(meta.get(_FIELD) or {})
        pending = {
            key: {
                "receipt": key,
                "destination": row.get("destination"),
                "selection": row.get("selection"),
                "part_ids": list((row.get("split") or {}).get("parts", {}).values()),
            }
            for key, row in rows.items() if isinstance(row, dict) and row.get("pending") is True
        }
        revision = _bot.queue_version
        if action == "review":
            return {"revision": revision, "pending": list(pending.values())}
        key = payload.get("receipt")
        discard = payload.get("discard_parts", False)
        if not isinstance(key, str) or type(discard) is not bool:
            raise web.HTTPBadRequest()
        if (type(payload.get("revision")) is not int or payload["revision"] != revision or key not in pending
                or qid in get_protected_qids({}) or qid in job_control.delivery_qids()):
            raise web.HTTPConflict()
        row = rows[key]
        if row.get("split") and not discard:
            rows[key] = {**row, "pending": False}
        else:
            del rows[key]
        if rows:
            meta[_FIELD] = rows
        else:
            meta.pop(_FIELD, None)
        if not await persist_queue_metadata_locked(qid, meta, save2db):
            raise web.HTTPServiceUnavailable()
        return {"ok": True, "revision": _bot.queue_version}
