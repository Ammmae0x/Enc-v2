"""Bounded, single-use reviews scoped to a dashboard principal."""

import re
import secrets
import time
from collections import OrderedDict

from aiohttp import web

from bot import queue_lock
from bot.config import _bot
from bot.utils.queue_scheduler import job_host
from bot.utils.queue_utils import get_protected_qids

_MAX_REVIEW_JOBS = 5000


_HDR_NAME = re.compile(r"(?<![a-z0-9])(?:hdr(?:10\+?)?|hlg|dolby[ ._-]?vision)(?![a-z0-9])", re.IGNORECASE)


def is_hdr_queue_item(entry, meta):
    for key in ("hdr", "is_hdr"):
        if type(meta.get(key)) is bool:
            return meta[key]
    transfer = meta.get("color_transfer")
    if transfer:
        return transfer in ("smpte2084", "arib-std-b67", "pq", "hlg")
    return bool(_HDR_NAME.search(str(entry[0] or "")))


class QueueFilter:
    def __init__(self, filters):
        self.host = str(filters.get("host", "")).lower().removeprefix("www.")
        self.status = filters.get("status")
        self.preset = filters.get("preset")
        self.priority = str(filters.get("priority", ""))
        self.term = str(filters.get("q", "")).casefold().strip()

    def matches(self, entry, meta, stage, *, host=None):
        status = self.status
        if status == "hdr":
            if not is_hdr_queue_item(entry, meta):
                return False
        elif status == "large":
            from bot.utils.queue_query import queue_item_size_bytes

            if queue_item_size_bytes(meta) < 1024**3:
                return False
        elif status == "ready":
            if stage not in ("queued", "reserved"):
                return False
        elif status == "waiting":
            if stage not in ("paused", "retrying", "held", "needs_subtitle", "delivery_pending"):
                return False
        elif status and status not in ("all", stage) and (
            status != "protected" or stage in ("queued", "paused", "retrying", "held", "needs_subtitle")
        ):
            return False
        if self.preset and self.preset != (meta.get("preset") or "default"):
            return False
        if self.priority and self.priority != str(meta.get("priority", 1)):
            return False
        if self.host and self.host != (job_host(entry, meta) if host is None else host):
            return False
        return (
            not self.term
            or self.term
            in f"{entry[0]} {meta.get('preset', '')} {meta.get('category', '')}".casefold()
        )


class Reviews:
    def __init__(self):
        self.pending = OrderedDict()

    async def request(self, data, actor, role):
        from bot.web.api import identity
        from bot.web.api_queue_view import recovery_stage
        from bot.workers.handlers import media_tools, queue_bulk

        now = time.monotonic()
        while self.pending and next(iter(self.pending.values()))[0] <= now:
            self.pending.popitem(last=False)
        if "review" in data:
            key = data["review"]
            item = self.pending.get(key) if isinstance(key, str) else None
            if not item or item[1:3] != (actor, role):
                raise web.HTTPConflict(reason="Expired review")
            _, _, _, op, priority, revision, selected = self.pending.pop(key)
            try:
                if op == "retry_transient":
                    n, _, _ = await media_tools._requeue_failed_jobs(
                        only_transient=True, selected=selected, revision=revision
                    )
                    if n:
                        from bot.utils.operations_audit import record

                        record("bulk_queue_edit", count=n)
                else:
                    ok, _, n = await queue_bulk._execute_bulk_queue_action(
                        op,
                        "dashboard selection",
                        action_arg=priority,
                        reviewed_ids=selected,
                        expected_revision=revision,
                    )
                    if not ok:
                        raise web.HTTPServiceUnavailable(
                            reason="Queue change was not saved"
                        )
            except queue_bulk.QueueRevisionConflict as exc:
                raise web.HTTPConflict(reason="Refresh queue and review again") from exc
            return {"ok": True, "affected": n, "revision": _bot.queue_version}
        op = data.get("action")
        filters = data.get("filters", {})
        ids = data.get("ids")
        priority = data.get("priority")
        if (
            op not in ("top", "pri", "pause", "resume", "dedup", "retry_transient")
            or op == "pri"
            and priority not in ("high", "normal", "low")
            or not isinstance(filters, dict)
            or filters.keys() - {"host", "status", "preset", "priority", "q"}
            or any(
                not isinstance(v, (str, int)) or len(str(v)) > 256
                for v in filters.values()
            )
            or ids is not None
            and (
                not isinstance(ids, list)
                or len(ids) > _MAX_REVIEW_JOBS
                or not all(isinstance(x, str) for x in ids)
            )
        ):
            raise web.HTTPBadRequest()
        if op == "retry_transient" and role not in ("admin", "owner"):
            raise web.HTTPForbidden()
        if op == "retry_transient" and ids is not None:
            raise web.HTTPBadRequest()
        ids = set(ids) if ids is not None else None
        queue_filter = QueueFilter(filters)
        async with queue_lock:
            revision = _bot.queue_version
            if type(data.get("revision")) is not int or revision != data["revision"]:
                raise web.HTTPConflict()
            if op == "retry_transient":
                selected = {}
                for row in _bot.failed_jobs:
                    entry = row.get("job_entry")
                    if (
                        entry and media_tools._failed_item_category(row)[1]
                        and queue_filter.matches(entry, row.get("queue_meta") or {}, "failed")
                    ):
                        selected[id(row)] = row
                        if len(selected) > _MAX_REVIEW_JOBS:
                            break
            else:
                protected = get_protected_qids(_bot.queue, include_slot_zero=True)
                duplicates = None
                if op == "dedup":
                    from bot.utils.ytdlp_utils import find_duplicate_queue_qids

                    duplicates = set(
                        find_duplicate_queue_qids(
                            _bot.queue,
                            _bot.queue_meta,
                            protected_qids=protected,
                            scope="queue_only",
                        )
                    )
                selected = set()
                wall_now = time.time()
                for key, entry in _bot.queue.items():
                    meta = _bot.queue_meta.get(key) or {}
                    if not isinstance(meta, dict):
                        continue
                    paused = bool(meta.get("host_paused"))
                    if key in protected and not (paused and op == "resume"):
                        continue
                    if ids is not None and identity(key) not in ids:
                        continue
                    if duplicates is not None and key not in duplicates:
                        continue
                    if (op == "pause" and paused) or (op == "resume" and not paused):
                        continue
                    if queue_filter.matches(entry, meta, recovery_stage(key, meta, "queued", wall_now)):
                        selected.add(key)
                        if len(selected) > _MAX_REVIEW_JOBS:
                            break
            if len(selected) > _MAX_REVIEW_JOBS:
                raise web.HTTPBadRequest(reason=f"Narrow the filter to {_MAX_REVIEW_JOBS} jobs")
            key = secrets.token_urlsafe(18) if selected else None
            if key:
                self.pending[key] = (
                    now + 600,
                    actor,
                    role,
                    op,
                    priority,
                    revision,
                    selected,
                )
                if len(self.pending) > 8:
                    self.pending.popitem(last=False)
        return {"review": key, "count": len(selected), "revision": revision}
