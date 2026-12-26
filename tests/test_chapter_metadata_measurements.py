"""Ignore unusable chapter clocks without spoiling valid timeline metadata."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

from bot.utils import caption_template, frame_selection


async def test_chapter_probe_keeps_valid_intervals(monkeypatch, tmp_path):
    path = tmp_path / "fixture.mkv"
    path.write_bytes(b"synthetic")
    rows = [
        {"start_time": "nan", "end_time": "25", "title": "Bad start"},
        {"start_time": "20", "end_time": "inf", "title": "Bad end"},
        {"start_time": None, "end_time": "25", "title": "Unknown start"},
        {"start_time": "0", "end_time": "10", "title": "Intro"},
        {"start_time": "10", "end_time": "100", "title": "Main"},
    ]
    stdout = asyncio.StreamReader()
    stdout.feed_data(json.dumps({"chapters": rows}).encode())
    stdout.feed_eof()
    process = SimpleNamespace(
        returncode=0,
        stdout=stdout,
        wait=AsyncMock(return_value=0),
        communicate=AsyncMock(return_value=(b"", b"")),
    )
    monkeypatch.setattr(frame_selection.asyncio, "create_subprocess_exec", AsyncMock(return_value=process))
    assert await frame_selection.extract_video_chapters(str(path)) == [
        {"start": 0.0, "end": 10.0, "title": "Intro"},
        {"start": 10.0, "end": 100.0, "title": "Main"},
    ]


def test_invalid_chapter_does_not_disable_valid_exclusions():
    chapters = [
        {"start": "nan", "end": "inf", "title": "Recap"},
        {"start": 0, "end": 10, "title": "Intro"},
        {"start": 95, "end": 100, "title": "Credits"},
    ]
    exclusions = frame_selection.get_excluded_chapter_ranges(chapters, 100)
    assert exclusions == [(0.0, 10.0), (95.0, 100.0)]
    picked, retained = frame_selection.plan_chapter_safe_timestamps([5, 50, 99], 100, exclusions)
    assert retained == exclusions
    assert len(picked) == 3
    assert all(10 < seek < 95 for seek in picked)


def test_caption_keeps_valid_chapters_after_invalid_rows():
    chapters = [
        {"start": "inf", "title": "Invalid"},
        {"start": "nan", "title": "Invalid"},
        {"start": None, "title": "Unknown"},
        {"start": True, "title": "Invalid"},
    ]
    chapters += [{"start": i * 10, "title": f"Section {i}"} for i in range(8)]
    context = caption_template.build_caption_context(filename="Fixture.mkv", chapters=chapters)
    assert context["chapters"].splitlines() == [f"0{i // 6}:{(i * 10) % 60:02d} Section {i}" for i in range(8)]
