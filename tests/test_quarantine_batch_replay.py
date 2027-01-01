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


async def test_quarantine_panel_keeps_blocked_records_without_replay_control(monkeypatch):
    from bot.utils import ui_utils

    held = {
        "blocked": {
            "count": 1, "record": {
                "name": "blocked", "err_type": "DOWNLOAD",
                "reason": "Cookie, login, or password required",
                "recovery_category": "transient_network",
            },
        },
        "telegram": {
            "count": 1, "record": {
                "name": "telegram", "err_type": "DOWNLOAD", "reason": "HTTP 403",
                "job_entry": [None, None, [0, 0, ["tg"], 0, [False, None]]],
            },
        },
    }
    monkeypatch.setattr(quarantine_utils, "held_rows", lambda: held)
    monkeypatch.setattr(quarantine_utils, "command", AsyncMock(return_value="Quarantine · 2 jobs"))
    monkeypatch.setattr(ui_utils, "ui_button", lambda label, *, data: NS(text=label, data=data))
    text, buttons = await quarantine_utils.panel()
    labels = [[btn.text for btn in row] for row in buttons]
    assert "Source-access blocked: 1" in text
    assert ["Drop blocked"] in labels
    assert ["Replay telegram", "Drop"] in labels
    assert labels[-1] == ["Replay Eligible (1)", "Clear All"]
    assert all("Replay blocked" not in row for row in labels)
    held.pop("telegram")
    text, buttons = await quarantine_utils.panel()
    labels = [[btn.text for btn in row] for row in buttons]
    assert labels == [["Drop blocked"], ["Clear All"]]
    assert "retained; replay unavailable" in text
    # Rendering performs only the existing read-only status command.
    assert quarantine_utils.command.await_args_list[-1].args == (["quarantine", "1"],)
    assert "blocked" in held
