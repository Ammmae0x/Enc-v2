"""Auto-split parts are delivered in numeric order past the two-digit padding."""

from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from bot.utils import sample_utils


@pytest.mark.asyncio
async def test_auto_split_keeps_part_100_after_part_99(monkeypatch, tmp_path):
    source = tmp_path / "episode.mkv"
    source.write_bytes(b"large fixture" * 100)
    out = tmp_path / "parts"

    async def segment(argv, **kwargs):
        dest = Path(argv[-1])
        for number in (101, 2, 100, 99, 11):
            path = dest.with_name(dest.name.replace("%02d", f"{number:02d}"))
            path.write_bytes(b"media")
        dest.with_name("episode [Part draft].mkv").write_bytes(b"not a numbered part")
        return 0, "", ""

    monkeypatch.setattr(sample_utils, "run_subprocess_exec", AsyncMock(side_effect=segment))
    parts = await sample_utils.split_file_for_telegram_limit(
        str(source), str(out), max_part_bytes=1000, duration=120.0,
    )
    assert [Path(p).name for p in parts] == [
        "episode [Part 02].mkv",
        "episode [Part 11].mkv",
        "episode [Part 99].mkv",
        "episode [Part 100].mkv",
        "episode [Part 101].mkv",
    ]
