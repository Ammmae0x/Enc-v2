"""Web subscriptions should wake only the RSS job, including a missing job."""
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest

from bot.config import _bot, conf
from bot.utils import db_utils, rss_utils
from bot.web import intake


@pytest.fixture
def scheduler(monkeypatch):
    fake = MagicMock()
    fake.running = True
    fake.state = 1
    fake.get_job.return_value = object()
    monkeypatch.setattr(rss_utils, "scheduler", fake)
    monkeypatch.setattr(rss_utils, "schedule_rss", Mock())
    monkeypatch.setattr(conf, "RSS_CHAT", "-100123")
    monkeypatch.setattr(_bot, "rss_dict", {"Feed": {
        "link":"https://example.com/rss.xml", "paused":True, "command":"/l",
        "chat":[None], "direct":True, "last_feed":"https://example.com/old.mp4",
    }})
    monkeypatch.setattr(db_utils, "save2db2", AsyncMock(return_value=True))
    monkeypatch.setattr(intake, "resolve_and_validate_public_http_url", AsyncMock(side_effect=lambda url, **kw: url))
    return fake


@pytest.mark.parametrize("action", ["add", "toggle"])
async def test_dashboard_wakes_paused_rss_job_without_restarting_shared_scheduler(scheduler, action):
    if action == "add":
        result = await intake.rss_action("add", {"title":"New", "url":"https://example.com/new.xml"})
    else:
        result = await intake.rss_action("toggle", {"title":"Feed", "paused":False})
    assert result["ok"]
    scheduler.resume_job.assert_called_once_with(rss_utils.RSS_JOB_ID)
    scheduler.start.assert_not_called()
    scheduler.resume.assert_not_called()


async def test_dashboard_restores_missing_rss_job_when_scheduler_already_runs(scheduler):
    scheduler.get_job.return_value = None
    await intake.rss_action("toggle", {"title":"Feed", "paused":False})
    rss_utils.schedule_rss.assert_called_once()
    scheduler.start.assert_not_called()


def test_dashboard_does_not_resume_globally_paused_scheduler(scheduler):
    scheduler.state = 2
    intake._resume_rss_scheduler()
    scheduler.resume_job.assert_called_once_with(rss_utils.RSS_JOB_ID)
    scheduler.resume.assert_not_called()


def test_dashboard_without_rss_chat_does_not_schedule(scheduler, monkeypatch):
    monkeypatch.setattr(conf, "RSS_CHAT", "0")
    intake._resume_rss_scheduler()
    scheduler.resume_job.assert_not_called()
    rss_utils.schedule_rss.assert_not_called()
