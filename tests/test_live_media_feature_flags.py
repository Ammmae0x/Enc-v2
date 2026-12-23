"""Media report flags must honor the live settings, not stale defaults."""
from types import SimpleNamespace

import pytest

from bot.config import _bot, conf
from bot.utils import job_timeline, storyboard, wrapped_report
from bot.workers.handlers import settings


@pytest.mark.parametrize(("key", "module"), [
    ("job_timeline_enabled", job_timeline),
    ("storyboard_enabled", storyboard),
    ("wrapped_report_enabled", wrapped_report),
])
def test_live_media_flag_takes_precedence(monkeypatch, key, module):
    monkeypatch.setattr(conf, key, True, raising=False)
    monkeypatch.setattr(_bot, key, False, raising=False)
    assert not module.is_enabled()
    monkeypatch.setattr(conf, key, False, raising=False)
    settings.update_runtime_setting(key, True, persist=False, sync_runtime=False)
    assert module.is_enabled()
    assert not module.is_enabled(SimpleNamespace(**{key: False}))
    settings.update_runtime_setting(key, False, persist=False, sync_runtime=False)
    assert not module.is_enabled()
