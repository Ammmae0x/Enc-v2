"""A failed settings write must not change the daily digest schedule."""

from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from bot.config import _bot
from bot.utils import db_utils
from bot.workers.auto import schedule
from bot.workers.handlers import media_tools, settings


@pytest.mark.parametrize("operation", ["08:15", "off"])
@pytest.mark.parametrize("write_failure", [False, OSError("disk read-only")])
async def test_digest_command_preserves_schedule_when_settings_write_fails(
    monkeypatch, tmp_path, operation, write_failure,
):
    config = tmp_path / ".settings.json"
    previous = '{"digest_time": "21:30"}\n'
    config.write_text(previous)
    monkeypatch.setattr(settings, "SETTINGS_FILE", str(config))
    monkeypatch.setattr(_bot, "digest_time", "21:30")
    monkeypatch.setattr(_bot, "digest_disabled", False, raising=False)
    writer = Mock(side_effect=write_failure) if isinstance(write_failure, OSError) else Mock(return_value=False)
    monkeypatch.setattr(settings, "atomic_write_text", writer)
    mirror = Mock()
    monkeypatch.setattr(db_utils, "schedule_mongo_mirror", mirror)
    scheduler = Mock(running=True)
    monkeypatch.setattr(schedule, "window_scheduler", scheduler)
    reply = AsyncMock()
    monkeypatch.setattr(media_tools, "reply_message", reply)
    monkeypatch.setattr(media_tools, "user_is_owner", lambda _: True)

    await media_tools.digest_cmd(NS(sender_id=1), operation, None)

    assert schedule.get_daily_digest_status()["time_24h"] == "21:30"
    assert _bot.digest_disabled is False
    assert "Schedule not changed" in reply.await_args.args[1]
    assert config.read_text() == previous
    writer.assert_called_once()
    mirror.assert_not_called()
    scheduler.add_job.assert_not_called()
    scheduler.remove_job.assert_not_called()
