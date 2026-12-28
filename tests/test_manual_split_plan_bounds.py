"""Reject over-limit manual split plans before allocating an unbounded list."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.utils import sample_utils
from bot.workers.handlers import media_tools, media_trim


@pytest.mark.parametrize("value", ["nan", "inf", "1e308", "-inf"])
def test_split_minutes_must_be_finite_in_seconds(value):
    with pytest.raises(ValueError):
        sample_utils.parse_split_args(f"-m {value}")


def test_manual_split_accepts_thirty_parts_and_existing_short_tail_merge():
    ranges = sample_utils.compute_split_ranges(1802.5, chunk_seconds=60)
    assert len(ranges) == 30
    assert ranges[0] == (0.0, 60.0, "Part01")
    assert ranges[-1] == (1740.0, 1802.5, "Part30")
    opts, _ = sample_utils.parse_split_args("-m 0.5")
    assert opts.minutes == 0.5


def test_split_rejects_thirty_first_part():
    with pytest.raises(ValueError, match="30 safety limit"):
        sample_utils.compute_split_ranges(1803.0, chunk_seconds=60)


def test_two_hour_split_with_subsecond_chunks_is_bounded():
    with pytest.raises(ValueError, match="30 safety limit"):
        sample_utils.compute_split_ranges(7200.0, chunk_seconds=0.06)


@pytest.mark.parametrize(("duration", "chunk"), [
    (float("inf"), 60.0),
    (float("nan"), 60.0),
    (120.0, float("inf")),
    (120.0, float("nan")),
])
def test_split_rejects_nonfinite_range_inputs(duration, chunk):
    assert sample_utils.compute_split_ranges(duration, chunk_seconds=chunk) == []


def test_chapter_split_stops_at_thirty_first_valid_chapter(monkeypatch):
    chapters = [
        {"start": idx * 2.0, "end": idx * 2.0 + 1.0, "title": f"Chapter {idx}"}
        for idx in range(50)
    ]
    # An empty chapter must not consume one of the existing part slots.
    chapters.insert(0, {"start": 0.0, "end": 0.0})
    real_sanitize = sample_utils.sanitize_filename
    seen = []

    def count_sanitize(value):
        seen.append(value)
        return real_sanitize(value)

    monkeypatch.setattr(sample_utils, "sanitize_filename", count_sanitize)
    with pytest.raises(ValueError, match="30 safety limit"):
        sample_utils.compute_split_ranges(100.0, chapters=chapters)
    assert len(seen) == 30


@pytest.mark.asyncio
async def test_split_command_rejects_oversize_plan_before_transcode(monkeypatch):
    event = SimpleNamespace(id=1)
    status = SimpleNamespace(id=2)
    editor = AsyncMock()
    cutter = AsyncMock()
    cleanup = AsyncMock()
    monkeypatch.setattr(media_tools, "_get_sender_id", lambda _event: 1)
    monkeypatch.setattr(media_tools, "user_is_allowed", lambda _sender: True)
    monkeypatch.setattr(media_tools, "reply_message", AsyncMock(return_value=status))
    monkeypatch.setattr(media_tools, "edit_message", editor)
    monkeypatch.setattr(
        media_tools, "_acquire_media_source",
        AsyncMock(return_value=("neutral.mp4", "neutral.mp4", None, event)),
    )
    monkeypatch.setattr(
        media_tools, "probe_media_details",
        AsyncMock(return_value={"duration": 1860.0, "has_audio": False}),
    )
    monkeypatch.setattr(media_tools, "run_trim_clip", cutter)
    monkeypatch.setattr(media_tools, "async_rmtree", cleanup)

    await media_trim.split_cmd(event, "-m 1", None)

    assert "more than 30 parts" in editor.await_args.args[1]
    assert "30 safety limit" in editor.await_args.args[1]
    cutter.assert_not_awaited()
    cleanup.assert_awaited_once()
