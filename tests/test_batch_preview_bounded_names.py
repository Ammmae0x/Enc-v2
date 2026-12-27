"""Batch selection preview keeps filename disambiguation bounded to visible rows."""
import tracemalloc

import pytest

from bot.utils import batch_utils


@pytest.mark.parametrize("page,start", [(1, 0), (2, 12), (99, 1176)])
async def test_preview_disambiguates_off_page_and_unselected_files(monkeypatch, page, start):
    files = [f"folder/{idx}.mkv" for idx in range(14)]
    files += ["elsewhere/0.MKV", "/absolute/other/13.MKV"]
    selection = {idx: 1 for idx in range(14)}
    monkeypatch.setattr(batch_utils, "PAGE_NO", page)
    monkeypatch.setattr(batch_utils, "STATUS_START", start)
    monkeypatch.setattr(batch_utils, "PARSE_STATUS", False)
    msg, _ = await batch_utils.get_preview_msg(files, selection)
    if page == 1:
        assert "0. `folder/0.mkv`" in msg
        assert "1. `1.mkv`" in msg
    else:
        assert "13. `folder/13.mkv`" in msg
        assert "12. `12.mkv`" in msg
        assert batch_utils.PAGE_NO == 2
        assert batch_utils.STATUS_START == 12


async def test_preview_does_not_allocate_index_for_hidden_unique_names(monkeypatch):
    files = [f"folder/{idx:06d}.mkv" for idx in range(20_000)]
    selection = dict.fromkeys(range(20_000), 1)
    monkeypatch.setattr(batch_utils, "PAGE_NO", 1)
    monkeypatch.setattr(batch_utils, "STATUS_START", 0)
    monkeypatch.setattr(batch_utils, "PARSE_STATUS", False)
    tracemalloc.start()
    try:
        msg, _ = await batch_utils.get_preview_msg(files, selection)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert "0. `000000.mkv`" in msg
    assert "11. `000011.mkv`" in msg
    assert "12. `000012.mkv`" not in msg
    assert peak < 400_000
