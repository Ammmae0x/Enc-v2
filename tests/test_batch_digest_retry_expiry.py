"""Retry digest tokens stay bounded without scheduling one timer per recap."""

import asyncio
from collections import OrderedDict
from types import SimpleNamespace
from unittest.mock import AsyncMock

from bot.utils import batch_digest
from bot.workers.auto import transcode_delivery


async def test_retry_digest_churn_has_no_per_recap_timer(monkeypatch):
    monkeypatch.setattr(batch_digest, "_RUNS", OrderedDict())
    monkeypatch.setattr(batch_digest, "_RETRIES", OrderedDict())
    monkeypatch.setattr(batch_digest, "get_runtime_flag", lambda _: True)
    clock = [100.0]
    monkeypatch.setattr(batch_digest, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    recap = AsyncMock(return_value=True)
    monkeypatch.setattr(transcode_delivery, "_send_final_recap", recap)
    loop = asyncio.get_running_loop()
    original = loop.call_later
    handles = []

    def track(*args, **kwargs):
        handle = original(*args, **kwargs)
        handles.append(handle)
        return handle

    monkeypatch.setattr(loop, "call_later", track)
    try:
        for i in range(500):
            batch_digest.record((i + 1, 1), batch=False, ok=False, name="fixture",
                                input_bytes=0, output_bytes=0)
            assert await batch_digest.send(i + 1)
        assert recap.await_count == 500
        assert len(batch_digest._RETRIES) == batch_digest._RUN_LIMIT
        assert not handles
        latest = next(reversed(batch_digest._RETRIES))
        assert batch_digest.retry_payload(latest) == (frozenset({(500, 1)}), None)
        clock[0] += batch_digest._RETRY_TTL
        assert batch_digest.retry_payload(latest) == (None, None)
        assert not batch_digest._RETRIES
    finally:
        for handle in handles:
            handle.cancel()


def test_mark_retried_prunes_expired_entries(monkeypatch):
    tokens = OrderedDict([
        ("live", (200, frozenset({(1, 1)}), None)),
        ("expired", (100, frozenset({(2, 1)}), None)),
        ("consumed", (200, frozenset({(3, 1)}), None)),
    ])
    monkeypatch.setattr(batch_digest, "_RETRIES", tokens)
    monkeypatch.setattr(batch_digest, "time", SimpleNamespace(monotonic=lambda: 100))
    batch_digest.mark_retried("consumed")
    assert list(tokens) == ["live"]
    assert batch_digest.retry_payload("live") == (frozenset({(1, 1)}), None)
