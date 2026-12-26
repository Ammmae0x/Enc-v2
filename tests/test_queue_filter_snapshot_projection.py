"""Read-only queue filter previews should not copy unrelated job state."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.config import _bot
from bot.utils import queue_query
from bot.workers.handlers import queue


class NotPreviewData:
    def __deepcopy__(self, memo):
        pytest.fail("Preview copied unrelated job metadata")


async def test_qfilter_does_not_copy_unrelated_metadata(monkeypatch):
    active, match, unmatched, orphan = (1, 1), (1, 2), (1, 3), (1, 4)
    rows = {
        active: ["active.mkv"],
        match: ["neutral episode.mkv"],
        unmatched: ["other.mkv"],
    }
    monkeypatch.setattr(queue, "get_queue", lambda: rows)
    monkeypatch.setattr(queue, "queue_lock", asyncio.Lock())
    monkeypatch.setattr(queue, "user_is_allowed", lambda _sender: True)
    monkeypatch.setattr(queue, "_get_in_flight_upload_qids", lambda: set())
    monkeypatch.setattr(queue_query, "register_qfilter_token", lambda *_: "fixture")
    monkeypatch.setattr(_bot, "queue_meta", {
        match: {
            "preset": "fast",
            "size_bytes": 2 << 20,
            "priority": 2,
            "target_size_bytes": 150 << 20,
            "unused_job_context": NotPreviewData(),
        },
        unmatched: {"size_bytes": 1 << 20, "unused_job_context": NotPreviewData()},
        orphan: {"size_bytes": NotPreviewData()},
    })
    monkeypatch.setattr(_bot, "encode_history", {"records": []})
    reply = AsyncMock()
    monkeypatch.setattr(queue, "reply_message", reply)
    monkeypatch.setattr(queue, "hbs", lambda value: f"bytes={value}")

    await queue.qfilter_cmd(SimpleNamespace(sender_id=1), "neutral preset:fast pri:high target:150M")
    html = reply.await_args.args[1]
    assert "neutral episode.mkv" in html
    assert "other.mkv" not in html
    assert "HIGH" in html
    assert "bytes=2097152" in html


def test_snapshot_retains_all_preview_fields_and_copies_mutable_legacy_values():
    from bot.workers.handlers.queue_views import _snapshot_filter_metadata

    key, malformed, missing, orphan = (1, 1), (1, 2), (1, 3), (1, 4)
    values = {
        "preset": "fast", "target_size_label": "150M", "target_size_bytes": 150 << 20,
        "spoiler": False, "priority": 2, "size_bytes": 1024,
        "media_seconds": 60, "codec": "hevc", "height": [720],
    }
    meta = {key: {**values, "unused": NotPreviewData()}, malformed: "legacy", orphan: NotPreviewData()}
    items = [(key, ["neutral.mkv"]), (malformed, ["legacy.mkv"]), (missing, ["missing.mkv"])]
    result = _snapshot_filter_metadata(items, meta)
    assert result == {key: values}
    meta[key]["height"].append(1080)
    assert result[key]["height"] == [720]
