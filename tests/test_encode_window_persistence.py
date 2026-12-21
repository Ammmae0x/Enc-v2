"""The encode window remains unchanged when its local settings can't be saved."""
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from bot.config import _bot, conf
from bot.utils import db_utils
from bot.workers.auto import schedule
from bot.workers.handlers import media_tools


@pytest.mark.parametrize("operation", ["01:00-07:00", "off"])
async def test_window_command_reports_write_failure_without_changing_runtime(monkeypatch, tmp_path, operation):
    store = tmp_path / ".window.txt"
    prior = {"start": "23:00", "end": "05:00", "active": False}
    monkeypatch.setattr(_bot, "encode_window", prior)
    monkeypatch.setattr(schedule, "WINDOW_FILE", str(store))
    monkeypatch.setattr(conf, "ENCODE_WINDOW", "23:00-05:00")
    monkeypatch.setattr(schedule, "atomic_write_text", Mock(side_effect=OSError("disk read-only")))
    mirror = Mock()
    monkeypatch.setattr(db_utils, "schedule_mongo_mirror", mirror)
    scheduler = Mock(running=True)
    monkeypatch.setattr(schedule, "window_scheduler", scheduler)
    apply = Mock()
    monkeypatch.setattr(schedule, "apply_window_state", apply)
    reply = AsyncMock()
    monkeypatch.setattr(media_tools, "reply_message", reply)
    monkeypatch.setattr(media_tools, "user_is_allowed", lambda _: True)
    monkeypatch.setattr(media_tools, "user_is_owner", lambda _: True)

    await media_tools.window_cmd(NS(sender_id=1), operation, None)

    assert _bot.encode_window is prior
    assert "not changed" in reply.await_args.args[1]
    scheduler.add_job.assert_not_called()
    scheduler.remove_job.assert_not_called()
    apply.assert_not_called()
    mirror.assert_not_called()


def test_window_disable_does_not_remove_schedule_if_unlink_fails(monkeypatch, tmp_path):
    store = tmp_path / ".window.txt"
    store.write_text("23:00-05:00\n")
    monkeypatch.setattr(conf, "ENCODE_WINDOW", "")
    scheduler = Mock()
    monkeypatch.setattr(schedule, "window_scheduler", scheduler)
    monkeypatch.setattr(schedule.os, "remove", Mock(side_effect=PermissionError("disk read-only")))

    with pytest.raises(OSError):
        schedule.disable_encode_window(path=str(store))

    assert store.read_text() == "23:00-05:00\n"
    scheduler.remove_job.assert_not_called()
