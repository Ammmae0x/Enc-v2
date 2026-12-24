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


@pytest.mark.parametrize("key,on,off,modules", [
    ("adaptive_per_title_mode", "auto", "off", ("adaptive_brain", "convex_hull")),
    ("studio_hdr_tonemap_mode", "hable", "off", ("preprocess_studio",)),
    ("studio_denoise_preset", "light", "off", ("preprocess_studio",)),
    ("studio_loudness_profile", "voice", "passthrough", ("preprocess_studio",)),
    ("studio_track_hygiene", True, False, ("preprocess_studio",)),
    ("workflow_engine_enabled", True, False, ("workflow_engine",)),
])
def test_live_encoding_controls_off_overrides_stale_startup(monkeypatch, key, on, off, modules):
    import importlib

    monkeypatch.setattr(conf, key, on, raising=False)
    monkeypatch.setattr(_bot, key, off, raising=False)
    for name in modules:
        module = importlib.import_module("bot.utils." + name)
        assert not module.is_enabled()
        settings.update_runtime_setting(key, on, persist=False, sync_runtime=False)
        assert module.is_enabled()
        settings.update_runtime_setting(key, off, persist=False, sync_runtime=False)
        assert not module.is_enabled()
