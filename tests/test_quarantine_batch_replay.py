"""Quarantine replay must not release a batch that has no files to run."""

from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from bot.config import _bot
from bot.utils import db_utils, quarantine_utils
from bot.workers.auto import transcode


@pytest.mark.parametrize("selection", [None, 2, 1])
async def test_quarantine_replay_requires_pending_batch_files(monkeypatch, tmp_path, selection):
    qid = (1, 32)
    entry = ["sample.torrent", (123456789, None), ("", "", ("qb", "batch."), None, (True, "https://example.test/sample.torrent"))]
    monkeypatch.setattr(quarantine_utils, "STORE", tmp_path / "quarantine.json")
    monkeypatch.setattr(_bot, "quarantine", {})
    monkeypatch.setattr(_bot, "quarantine_max_failures", 1)
    save = AsyncMock(return_value=True)
    monkeypatch.setattr(db_utils, "save2db", save)
    transcode._record_failed_job(qid, entry[0], "corrupt", job_val=entry, err_type="INPUT_INVALID")
    token = quarantine_utils.key(qid)
    assert token in quarantine_utils.held_rows()
    if selection is not None:
        _bot.batch_queue[qid] = [NS(file_list=["sample.mkv"]), {0: selection}]

    msg = await quarantine_utils.command(["replay", "all"])
    if selection == 1:
        assert "Requeued 1" in msg
        assert token not in quarantine_utils.held_rows()
        assert qid in _bot.queue
        save.assert_awaited_once()
    else:
        assert "Skipped 1 batch" in msg
        assert token in quarantine_utils.held_rows()
        assert qid not in _bot.queue and qid not in _bot.queue_meta
        save.assert_not_awaited()
