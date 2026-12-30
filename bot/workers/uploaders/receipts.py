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
        return row if isinstance(row, dict) and row.get("pending") is False else None

    async def _write(self, destination, chat_id, receipt, *, start=False):
        from bot.utils.db_utils import save2db
        from bot.utils.queue_utils import persist_queue_metadata_locked

        async with queue_lock:
            if not self._enabled():
                return
            meta = dict(_bot.queue_meta.get(self.qid) or {})
            rows = dict(self._records())
            key = self._key(destination, chat_id)
            if start and rows.get(key):
                raise DeliverySettlementError("Delivery already recorded or awaiting reconciliation")
            if receipt is None:
                rows.pop(key, None)
            else:
                if key not in rows and len(rows) >= _MAX_RECEIPTS:
                    raise DeliverySettlementError("Delivery receipt limit reached")
                rows[key] = receipt
            meta[_FIELD] = rows
            try:
                saved = await persist_queue_metadata_locked(self.qid, meta, save2db)
            except Exception as exc:
                raise DeliverySettlementError("Delivery receipt write awaiting settlement") from exc
            if not saved:
                raise DeliverySettlementError("Delivery receipt write failed")

    async def begin(self, destination, chat_id):
        await self._write(destination, chat_id, {"pending": True, "selection": self.selection}, start=True)

    async def finish(self, destination, chat_id, result):
        if result.receipt_unconfirmed:
            return
        if result.state == "CANCELLED" and getattr(_bot, "shutting_down", False):
            return
        receipt = None
        if result.success:
            messages = result.messages or ([result.message] if result.message else [])
            ids = []
            for message in messages[:_MAX_MESSAGES]:
                mid = getattr(message, "id", None)
                if type(mid) is int:
                    ids.append(mid)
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
        await self._write(destination, chat_id, receipt)
