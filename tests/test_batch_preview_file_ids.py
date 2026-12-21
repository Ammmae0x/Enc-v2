import re
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.utils import batch_utils
from bot.workers.handlers import queue


@pytest.mark.asyncio
async def test_batch_preview_number_selects_the_displayed_file_after_reordering(monkeypatch):
    files = ["Episode 10.mkv", "Episode 20.mkv", "Episode 2.mkv"]
    selection = {2: 1, 0: 1, 1: 1}  # Dashboard natural ordering preserves original file IDs
    monkeypatch.setattr(batch_utils, "STATUS_START", 0)
    monkeypatch.setattr(batch_utils, "PAGE_NO", 1)
    monkeypatch.setattr(batch_utils, "PARSE_STATUS", False)
    monkeypatch.setattr(queue, "get_preview", lambda list=False: files if list else selection)
    monkeypatch.setattr(queue, "user_is_owner", lambda _user: True)
    monkeypatch.setattr(queue, "try_delete", AsyncMock())
    monkeypatch.setattr(queue, "asyncio", SimpleNamespace(sleep=AsyncMock()))
    msg, _ = await batch_utils.get_preview_msg(files, selection)
    entry = re.match(r"(\d+)\. `Episode 2\.mkv`", msg)
    assert entry is not None

    event = SimpleNamespace(sender_id=101, reply=AsyncMock())
    await queue.enselect(event, f"-d {entry[1]}", None)
    assert selection == {2: 0, 0: 1, 1: 1}


@pytest.mark.asyncio
async def test_batch_preview_later_page_uses_original_ids(monkeypatch):
    files = [f"Episode {idx}.mkv" for idx in range(14)]
    selection = {idx: 1 for idx in reversed(range(14))}
    monkeypatch.setattr(batch_utils, "STATUS_START", 12)
    monkeypatch.setattr(batch_utils, "PAGE_NO", 2)
    monkeypatch.setattr(batch_utils, "PARSE_STATUS", False)
    msg, _ = await batch_utils.get_preview_msg(files, selection)
    assert msg.startswith("1. `Episode 1.mkv`")
    assert "0. `Episode 0.mkv`" in msg


@pytest.mark.asyncio
@pytest.mark.parametrize("active_state", [1, 2])
async def test_batch_status_keeps_another_pending_file_with_the_same_basename(
    monkeypatch, active_state
):
    from bot.workers.auto import status

    qid = (1, 1)
    monkeypatch.setattr(
        batch_utils, "get_bqueue",
        lambda: {qid: [
            SimpleNamespace(file_list=["season1/Intro.mkv", "season2/Intro.mkv"]),
            {0: active_state, 1: 1},
        ]},
    )
    monkeypatch.setattr(status.encode_info, "queue_id", qid)
    monkeypatch.setattr(status.encode_info, "select", 0)
    monkeypatch.setattr(status.encode_info, "_current", "Intro.mkv")
    monkeypatch.setattr(status.encode_info, "current", None)
    monkeypatch.setattr(batch_utils, "qparse", AsyncMock(side_effect=lambda name, **_: name))

    result = await status.batch_status_preview("", "", "")
    assert result.count("`Intro.mkv`") == 1
