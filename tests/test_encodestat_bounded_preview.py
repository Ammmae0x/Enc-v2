"""Periodic encoder status retains only the rows it renders."""

import weakref
from types import SimpleNamespace

import pytest

from bot.config import _bot
from bot.workers.auto import status


class Row(list):
    pass


def row(name, mode="none"):
    return Row([name, (1, None), (None, None, ("tg", mode), None, (False, None))])


@pytest.fixture
def local_status(monkeypatch):
    async def me(*_):
        return SimpleNamespace(first_name="Bot")

    async def codec(*_):
        return "HEVC"

    async def parse(name, *_):
        return name

    monkeypatch.setattr(status.tg_gate, "get_cached_me", me)
    monkeypatch.setattr(status, "get_codec", codec)
    monkeypatch.setattr(status, "qparse", parse)
    monkeypatch.setattr(status, "enmoji", lambda: "*")
    monkeypatch.setattr(status, "enquotes", lambda: "idle")
    monkeypatch.setattr(status, "get_pause_status", lambda: 1)
    monkeypatch.setattr(status.encode_info, "queue_id", None)
    monkeypatch.setattr(status.encode_info, "current", "")
    monkeypatch.setattr(status, "_in_flight_upload_qids", lambda: frozenset())


async def test_status_drops_unrendered_queue_rows_before_await(monkeypatch, local_status):
    _bot.queue.update({i: row(f"clip-{i}") for i in range(12)})
    tail = weakref.ref(_bot.queue[11])
    monkeypatch.setattr(status.encode_info, "queue_id", 1)
    monkeypatch.setattr(status.encode_info, "current", "clip-1")
    monkeypatch.setattr(status, "_in_flight_upload_qids", lambda: frozenset({0, 2, 999}))

    async def parse(name, *_):
        _bot.queue.clear()
        assert tail() is None
        return name

    monkeypatch.setattr(status, "qparse", parse)
    result = await status.encodestat()
    assert "Uploading (Stage 3):** `2` item(s)" in result
    assert "1. `clip-3`" in result and "6. `clip-8`" in result
    assert "__+3 more…__" in result
    assert "clip-11" not in result


@pytest.mark.parametrize("active,current,in_flight,expected", [
    (None, "", set(), ["clip-0", "clip-1", "clip-2"]),
    (None, "running", set(), ["clip-1", "clip-2"]),
    (None, "running", {0}, ["clip-2"]),
    (1, "", {0}, ["clip-2"]),
    (99, "", {99}, ["clip-0", "clip-1", "clip-2"]),
    (None, "", {0, 1, 2}, []),
])
async def test_status_preview_protection(monkeypatch, local_status, active, current, in_flight, expected):
    _bot.queue.update({i: row(f"clip-{i}") for i in range(3)})
    monkeypatch.setattr(status.encode_info, "queue_id", active)
    monkeypatch.setattr(status.encode_info, "current", current)
    monkeypatch.setattr(status, "_in_flight_upload_qids", lambda: frozenset(in_flight))
    result = await status.encodestat()
    for i in range(3):
        assert (f"`clip-{i}`" in result) == (f"clip-{i}" in expected)
    count = len(in_flight & set(_bot.queue))
    if count:
        assert f"Uploading (Stage 3):** `{count}` item(s)" in result


async def test_status_batch_counts_remaining_without_uploads(monkeypatch, local_status):
    _bot.queue.update({0: row("upload"), 1: row("batch", "batch."), 2: row("next")})
    monkeypatch.setattr(status.encode_info, "queue_id", 1)
    monkeypatch.setattr(status, "_in_flight_upload_qids", lambda: frozenset({0}))

    async def batch_preview(msg, *_):
        return msg + "BATCH"

    monkeypatch.setattr(status, "batch_status_preview", batch_preview)
    result = await status.encodestat()
    assert "BATCH" in result and "__(+1 more item(s) on queue.)__" in result


@pytest.mark.parametrize("start,skip,expected,remaining", [
    (2, (), 2, 2),
    (-2, (), 8, 0),
    (8, (0, 1, 999), 2, 2),
])
async def test_preview_standalone_keeps_offset_and_exclusions(local_status, start, skip, expected, remaining):
    rows = {i: row(f"clip-{i}") for i in range(10)}
    result = await status.queue_status_preview(start, "", rows, skip_keys=skip)
    assert f"1. `clip-{expected}`" in result
    if remaining:
        assert f"__+{remaining} more…__" in result
    else:
        assert "more…" not in result
