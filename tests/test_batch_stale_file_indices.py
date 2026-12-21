"""A stale file ID in a saved batch must not hide or replace valid selections."""
from types import SimpleNamespace

import pytest

from bot.utils import batch_utils


@pytest.mark.parametrize("invalid_id", [-1, 5])
async def test_batch_readers_skip_stale_file_indices(monkeypatch, invalid_id):
    qid = (1, 2)
    torrent = SimpleNamespace(file_list=["one/First.mkv", "two/Second.mkv"])
    selected = {invalid_id: 1, 0: 1, 1: 0}
    monkeypatch.setattr(batch_utils, "get_bqueue", lambda: {qid: [torrent, selected]})
    assert batch_utils.get_downloadable_batch(qid) == ("one/First.mkv", 0, "First.mkv")
    assert await batch_utils.get_batch_list(queue_id=qid, parse=False, get_nleft=True) == (["First.mkv"], None)
    monkeypatch.setattr(batch_utils, "STATUS_START", 0)
    monkeypatch.setattr(batch_utils, "PAGE_NO", 1)
    monkeypatch.setattr(batch_utils, "PARSE_STATUS", False)
    card, _ = await batch_utils.get_preview_msg(torrent.file_list, selected)
    assert "0. `First.mkv`" in card and f"{invalid_id}. `" not in card
    assert selected == {invalid_id: 1, 0: 1, 1: 0}
