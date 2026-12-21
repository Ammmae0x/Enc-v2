"""The batch selector identifies files sharing a basename in different folders."""
from unittest.mock import AsyncMock

import pytest

from bot.utils import batch_utils
from bot.utils.ui_utils import utf16_len


@pytest.mark.parametrize("parsed", [False, True])
async def test_preview_disambiguates_duplicate_filenames(monkeypatch, parsed):
    files = ["extras/Intro.mkv", "Season 2/Intro.mkv", "Season 2/Finale.mkv"]
    names = {0: 1, 1: 0, 2: 1}
    monkeypatch.setattr(batch_utils, "STATUS_START", 0)
    monkeypatch.setattr(batch_utils, "PAGE_NO", 1)
    monkeypatch.setattr(batch_utils, "PARSE_STATUS", parsed)
    monkeypatch.setattr(batch_utils, "qparse", AsyncMock(side_effect=lambda name, **_: f"Parsed {name}"))
    card, _ = await batch_utils.get_preview_msg(files, names)
    prefix = "Parsed " if parsed else ""
    assert f"0. `extras/{prefix}Intro.mkv`" in card
    assert f"1. `Season 2/{prefix}Intro.mkv`" in card
    assert f"2. `{prefix}Finale.mkv`" in card


async def test_long_preview_labels_do_not_hide_any_file_ids(monkeypatch):
    files = [f"{idx:02d}-{'🎞' * 112}/{'🎞' * 120}.mkv" for idx in range(12)]
    monkeypatch.setattr(batch_utils, "STATUS_START", 0)
    monkeypatch.setattr(batch_utils, "PAGE_NO", 1)
    monkeypatch.setattr(batch_utils, "PARSE_STATUS", False)
    card, _ = await batch_utils.get_preview_msg(files, {idx: 1 for idx in range(12)})
    assert utf16_len(card) < 4096
    assert all(f"{idx}. `{idx:02d}-" in card for idx in range(12))
