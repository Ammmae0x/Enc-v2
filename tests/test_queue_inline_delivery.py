"""Show inline delivery without exposing it as a cancellable encoder stage."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.config import _bot
from bot.web import api
from bot.workers.auto import job_control, transcode, transcode_download, transcode_encode, transcode_post


async def test_thing_exposes_inline_delivery_and_pipeline_handoff(monkeypatch):
    qid = (1, 2)
    _bot.queue[qid] = ["Test.mkv", (1, None), []]
    monkeypatch.setattr(api.einfo, "queue_id", qid)
    entered, release = asyncio.Event(), asyncio.Event()

    async def acquire(ctx):
        ctx.queue_id = qid
        return True

    async def deliver(ctx):
        entered.set()
        await release.wait()

    monkeypatch.setattr(transcode_download, "acquire", acquire)
    monkeypatch.setattr(transcode_encode, "encode_media", AsyncMock(return_value=True))
    monkeypatch.setattr(transcode_post, "deliver", deliver)
    monkeypatch.setattr(transcode_post, "cleanup", AsyncMock())
    consumer = asyncio.create_task(transcode.thing())
    try:
        await asyncio.wait_for(entered.wait(), timeout=2)
        snapshot = await api.snapshot("/api/queue", {})
        assert snapshot["items"][0]["stage"] == "delivery"
        assert snapshot["items"][0]["active"] is True
        assert job_control.active is None, "delivery must not expose encoder cancellation"

        # If delivery is being handed off, the pipeline's actual state wins.
        monkeypatch.setattr(api.upload_pipeline, "_in_flight_qids", {qid})
        assert (await api.snapshot("/api/queue", {}))["items"][0]["stage"] == "delivery_pending"
    finally:
        release.set()
        await consumer
    assert not job_control.delivery_qids()


@pytest.mark.parametrize("failure", ["error", "cancel"])
async def test_inline_delivery_marker_clears_after_abnormal_exit(failure):
    job = SimpleNamespace(queue_id=(1, 3))
    entered = asyncio.Event()

    async def action(ctx):
        entered.set()
        if failure == "error":
            raise RuntimeError("delivery failed")
        await asyncio.Event().wait()

    task = asyncio.create_task(job_control.run_delivery(job, action))
    if failure == "error":
        with pytest.raises(RuntimeError, match="delivery failed"):
            await task
    else:
        await entered.wait()
        assert job.queue_id in job_control.delivery_qids()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert not job_control.delivery_qids()
    assert job_control.active is None
