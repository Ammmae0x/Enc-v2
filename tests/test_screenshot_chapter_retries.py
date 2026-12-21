from unittest.mock import AsyncMock

import pytest
from PIL import Image

from bot.config import _bot
from bot.utils import screenshot_utils


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "start", "end", "skip_enabled", "expect_avoidance", "expected"),
    [
        ("black", 12.0, 17.0, True, True, 10.0),
        ("missing", 10.25, 10.75, True, True, 9.5),
        ("black", 0.0, 19.0, True, False, 13.0),
        ("black", 12.0, 17.0, False, False, 13.0),
    ],
)
async def test_screenshot_retries_respect_chapter_avoidance(
    tmp_path, monkeypatch, mode, start, end, skip_enabled, expect_avoidance, expected
):
    source = tmp_path / "source.mkv"
    source.touch()
    monkeypatch.setattr(_bot, "chapter_skip_frames", skip_enabled)
    monkeypatch.setattr(_bot, "smart_frame_avoid_black", mode == "black")
    monkeypatch.setattr(
        screenshot_utils,
        "extract_video_chapters",
        AsyncMock(return_value=[{"title": "Opening", "start": start, "end": end}]),
    )
    attempts = []

    async def extract(_source, ts, target):
        attempts.append(ts)
        if ts == 10.0 and mode == "missing":
            return False
        with Image.new("RGB", (16, 16), "black" if ts == 10.0 else "white") as frame:
            frame.save(target)
        return True

    monkeypatch.setattr(screenshot_utils, "_extract_frame", extract)
    frames = await screenshot_utils.generate_screenshots(
        str(source), count=1, work_dir=str(tmp_path / "frames"),
        overlay_timestamps=False, duration=20.0,
    )

    assert [ts for ts, _ in frames] == [expected]
    assert (not any(start <= ts <= end for ts in attempts)) is expect_avoidance


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("candidates", "start", "end", "black_at_ten"),
    [([10.0, 18.0, 19.0], 12.0, 17.0, True), ([10.0], 9.85, 10.7, False)],
)
async def test_smart_thumbnail_never_seeks_into_skipped_chapter(
    tmp_path, monkeypatch, candidates, start, end, black_at_ten
):
    from bot.utils import os_utils

    monkeypatch.setattr(_bot, "chapter_skip_frames", True)
    monkeypatch.setattr(_bot, "smart_frame_avoid_black", black_at_ten)
    monkeypatch.setattr(os_utils, "get_smart_thumbnail_timestamps", lambda _: candidates)
    monkeypatch.setattr(
        os_utils,
        "extract_video_chapters",
        AsyncMock(return_value=[{"title": "Opening", "start": start, "end": end}]),
    )
    attempts = []

    async def extract(cmd):
        ts = float(cmd[cmd.index("-ss") + 1])
        attempts.append(ts)
        with Image.new("RGB", (16, 16), "black" if ts == 10.0 and black_at_ten else "white") as image:
            image.save(cmd[-2])
        return None, "", ""

    monkeypatch.setattr(os_utils, "enshell", extract)
    out, chosen = await os_utils.select_best_video_thumbnail(
        "source.mkv", output=str(tmp_path / "thumb.jpg"), duration=20, with_timestamp=True,
    )

    assert out == str(tmp_path / "thumb.jpg")
    assert chosen in attempts
    assert not any(start <= ts <= end for ts in attempts)
