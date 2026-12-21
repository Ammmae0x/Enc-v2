from pathlib import Path

import pytest
from PIL import Image

from bot.config import _bot
from bot.utils import screenshot_utils


@pytest.mark.asyncio
@pytest.mark.parametrize("primary_failure", [False, True])
async def test_gallery_frame_search_discards_duplicate_selected_timestamps(
    tmp_path, monkeypatch, primary_failure
):
    source = tmp_path / "clip.mkv"
    source.touch()
    folder = tmp_path / "screenshots"
    monkeypatch.setattr(_bot, "chapter_skip_frames", False)
    monkeypatch.setattr(_bot, "smart_frame_avoid_black", True)

    async def extract(_source, timestamp, path):
        with Image.new("RGB", (18, 18), "black" if timestamp == 3.0 else "white") as im:
            im.save(path)
        return True

    monkeypatch.setattr(screenshot_utils, "_extract_frame", extract)
    if primary_failure:
        async def select(extract_frame, timestamp, _duration, path):
            if timestamp == 3.0:
                return False, timestamp
            # The fallback starts at an unused time but its frame search
            # chooses the timestamp already kept by the other primary.
            selected = 6.0 if timestamp == 3.5 else timestamp
            return await extract_frame(selected, path), selected

        monkeypatch.setattr(screenshot_utils, "select_frame", select)

    frames = await screenshot_utils.generate_screenshots(
        str(source), duration=9.0, count=2, work_dir=str(folder), overlay_timestamps=False,
    )

    assert len(frames) == 2
    assert len({ts for ts, _ in frames}) == 2
    assert frames[1][0] == 6.0
    assert {Path(path) for _, path in frames} == set(folder.glob("*.jpg"))


def test_screenshot_timestamp_does_not_wrap_when_rounding_reaches_one_hour():
    assert screenshot_utils.format_timestamp(3599.8, 3599.95) == "01:00:00"
