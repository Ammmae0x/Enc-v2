from types import SimpleNamespace
from unittest.mock import AsyncMock
import time

from aiohttp import web
import pytest

from bot.config import _bot
from bot.utils import history_utils, queue_intel, queue_query
from bot.web.queue_bulk import Reviews
from bot.workers.handlers import queue


@pytest.mark.parametrize("count", [2500, 5000])
def test_scheduler(count, monkeypatch):
    monkeypatch.setattr(_bot, "encode_history", {})
    rows = [(i, [str(i)]) for i in range(count)]
    meta = {i: dict(size_bytes=(count - i) * 1000) for i, _ in rows}
    s = SimpleNamespace(queue_meta=meta, queue_scheduler="fifo")
    assert queue_intel.choose(rows, s)[0] == 0
    s.queue_scheduler = "sjf"
    assert queue_intel.choose(rows, s)[0] == count - 1
    meta[0]["enqueued_at"] = time.time() - 21601
    s.queue_scheduler = "smart_hybrid"
    assert queue_intel.choose(rows, s)[0] == 0
    meta[21]["priority"] = 2
    assert queue_intel.choose(rows, s)[0] == 21


async def test_ewma(monkeypatch):
    monkeypatch.setattr(history_utils, "save2db2", AsyncMock(return_value=True))
    monkeypatch.setattr(_bot, "encode_history", {})

    async def sample(t, copy=False):
        await history_utils.record_encode_history(
            name="fixture",
            input_bytes=100 << 20,
            output_bytes=10 << 20,
            elapsed_s=t,
            media_seconds=100,
            codec="libx265",
            height=720,
            preset="custom",
            remuxed=copy,
        )

    await sample(50)
    await sample(100)
    await sample(1, True)
    assert history_utils.bucket_seconds(100, 0, "hevc", 720) == pytest.approx(62.5)
    assert history_utils.bucket_seconds(0, 100 << 20, "hevc", 720) == pytest.approx(
        100 / 1.75
    )
    assert len(_bot.encode_history["speed_ewma"]) <= 128


async def test_review_and_rollback(monkeypatch):
    def entry(i):
        return [
            f"{i}.mkv",
            (1, None),
            ("v", "x", ("http", ""), None, (None, f"https://video.example/{i}")),
        ]

    rows = {(1, i): entry(i) for i in range(3)}
    monkeypatch.setattr(_bot, "queue", rows)
    monkeypatch.setattr(_bot, "queue_meta", {})
    monkeypatch.setattr(_bot, "queue_version", 9)
    monkeypatch.setattr(queue, "get_queue", lambda: rows)
    save = AsyncMock(return_value=True)
    monkeypatch.setattr(queue, "save2db", save)
    reviews = Reviews()

    async def run(payload, actor="abc"):
        return await reviews.request(payload, actor, "operator")

    try:
        r = await run(
            dict(action="pause", filters={"host": "video.example"}, revision=9)
        )
        assert r["count"] == 2
        with pytest.raises(web.HTTPConflict):
            await run(dict(review=r["review"]), "other")
        assert (await run(dict(review=r["review"])))["affected"] == 2
        assert _bot.queue_meta[(1, 1)]["host_paused"]
        save.return_value = False
        ok, _, _ = await queue._execute_bulk_queue_action("resume", "status:paused")
        assert not ok and _bot.queue_meta[(1, 2)]["host_paused"]
        with pytest.raises(web.HTTPForbidden):
            await run(dict(action="retry_transient", revision=10))
    finally:
        queue_query.clear_queue_undo_snapshot()


async def test_oversized_bulk_review_stops_at_first_excess_match(monkeypatch):
    from bot.web import queue_bulk

    class CountedRows(dict):
        visited = 0

        def items(self):
            for row in super().items():
                self.visited += 1
                yield row

    rows = CountedRows.fromkeys(((1, idx) for idx in range(50_000)), ["Fixture", (1, None), []])
    monkeypatch.setattr(_bot, "queue", rows)
    monkeypatch.setattr(_bot, "queue_meta", {})
    monkeypatch.setattr(_bot, "queue_version", 1)
    monkeypatch.setattr(queue_bulk, "get_protected_qids", lambda *_args, **_kw: set())
    reviews = Reviews()

    with pytest.raises(web.HTTPBadRequest, match="Narrow the filter to 5000 jobs"):
        await reviews.request({"action": "pause", "revision": 1}, "actor", "operator")
    assert rows.visited == 5001
    assert not reviews.pending
