"""A cancelled history owner must settle persistence before another mutation."""
import asyncio
import threading

import pytest

from bot.config import _bot
from bot.utils import history_utils


@pytest.mark.parametrize("operation", ["append", "clear"])
@pytest.mark.parametrize("outcome", ["success", "refused", "error"])
@pytest.mark.parametrize("cancellations", [1, 2])
async def test_history_write_settles_before_next_mutation(
    monkeypatch, operation, outcome, cancellations,
):
    record = {"name": "old.mkv", "input_bytes": 100, "output_bytes": 50,
              "timestamp": 1_700_000_000.0}
    monkeypatch.setattr(_bot, "encode_history", {
        "total_jobs": 1, "total_input_bytes": 100, "total_output_bytes": 50,
        "records": [record],
    })
    entered = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    second_write = asyncio.Event()
    calls = []

    def first_worker():
        entered.set()
        try:
            if not release.wait(5):
                raise AssertionError("test did not release first worker")
            if outcome == "error":
                raise OSError("synthetic write failure")
            return outcome == "success"
        finally:
            finished.set()

    async def save(snapshot, key, **kwargs):
        calls.append([row["name"] for row in snapshot["records"]])
        if len(calls) == 1:
            return await asyncio.to_thread(first_worker)
        second_write.set()
        return True

    monkeypatch.setattr(history_utils, "save2db2", save)

    async def append(name):
        await history_utils.record_encode_history(
            name=name, input_bytes=100, output_bytes=50, elapsed_s=1,
        )

    first = asyncio.create_task(
        append("first.mkv") if operation == "append" else history_utils.clear_encode_history()
    )
    second = None
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        for _ in range(cancellations):
            first.cancel()
            await asyncio.sleep(0)
        second = asyncio.create_task(append("second.mkv"))
        # Allow both the cancellation handler and the competing mutation to
        # run; the worker is deterministically gated until release below.
        for _ in range(5):
            await asyncio.sleep(0)
        assert not first.done()
        assert not finished.is_set()
        assert not second_write.is_set()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(first, 3)
        await asyncio.wait_for(second, 3)
        assert finished.is_set()
        assert second_write.is_set()
        expected = ["old.mkv"]
        if outcome == "success":
            expected = expected + ["first.mkv"] if operation == "append" else []
        expected.append("second.mkv")
        assert calls[-1] == expected
        assert [r["name"] for r in _bot.encode_history["records"]] == expected
        assert _bot.encode_history["total_jobs"] == len(expected)
    finally:
        release.set()
        await asyncio.gather(first, *([second] if second is not None else []), return_exceptions=True)
        await asyncio.to_thread(finished.wait, 3)
