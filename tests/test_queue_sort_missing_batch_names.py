"""Sorting the queue does not require naming information for every saved batch."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.config import _bot
from bot.workers.handlers import queue, queue_bulk


@pytest.mark.parametrize("files, stale_index", [([], 4), (["Ep 10", "Ep 2"], 9), (["Ep 10", "Ep 2"], -1)])
async def test_natural_sort_leaves_batch_with_missing_file_names_intact(monkeypatch, files, stale_index):
    save = AsyncMock(return_value=True)
    monkeypatch.setattr(queue, "save2db_queue_and_batches", save)
    _bot.queue.update({1: ["Active"], 2: ["Show S01E10"], 3: ["Show S01E2"], 4: ["Show S01E3"]})
    stale = [SimpleNamespace(file_list=files), {0: 1, stale_index: 1}]
    good = [SimpleNamespace(file_list=["Ep 10", "Ep 2"]), {0: 1, 1: 1}]
    _bot.batch_queue.update({2: stale, 4: good})

    result = await queue_bulk.sort_pending("natural")

    assert list(_bot.queue) == [1, 3, 4, 2]
    assert _bot.batch_queue[2] is stale
    assert list(stale[1]) == [0, stale_index]
    assert list(_bot.batch_queue[4][1]) == [1, 0]
    assert result["batches"] == 1
    save.assert_awaited_once()
