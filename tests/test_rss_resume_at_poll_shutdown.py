from unittest.mock import AsyncMock, Mock

import pytest

from bot.config import _bot, conf
from bot.utils import db_utils, rss_utils
from bot.web import intake


@pytest.mark.asyncio
@pytest.mark.parametrize("resume_during_release", [False, True])
async def test_rss_poll_does_not_pause_a_feed_resumed_during_cleanup(
    monkeypatch, resume_during_release
):
    monkeypatch.setattr(conf, "RSS_CHAT", "-100123")
    monkeypatch.setattr(_bot, "rss_ran_once", False)
    monkeypatch.setattr(
        _bot, "rss_dict", {"Show": {"paused": True, "link": "https://example.com/feed.xml"}}
    )
    monkeypatch.setattr(db_utils, "save2db2", AsyncMock(return_value=True))
    pause = Mock()
    resume = Mock()
    monkeypatch.setattr(rss_utils, "pause_rss_job", pause)
    monkeypatch.setattr(intake, "_resume_rss_scheduler", resume)
    monkeypatch.setattr(rss_utils, "acquire_pause_lease", Mock(return_value="lease"))

    async def release(_lease):
        if resume_during_release:
            result = await intake.rss_action("toggle", {"title": "Show", "paused": False})
            assert result["ok"]

    monkeypatch.setattr(rss_utils, "release_pause_lease", release)
    await rss_utils.rss_monitor()

    if resume_during_release:
        assert not _bot.rss_dict["Show"]["paused"]
        resume.assert_called_once()
        pause.assert_not_called()
    else:
        pause.assert_called_once()
        resume.assert_not_called()
    assert not _bot.rss_ran_once
