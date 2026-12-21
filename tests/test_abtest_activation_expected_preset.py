"""An A/B comparison can only activate the tested version of a preset."""

import time
from collections import OrderedDict
from unittest.mock import AsyncMock

import pytest

from bot.utils import preset_utils
from bot.workers.handlers import media_tools, media_visuals


@pytest.mark.asyncio
async def test_abtest_rejects_edit_that_wins_before_activation_lock(monkeypatch):
    tested = 'ffmpeg -i "{}" -c:v libx264 -crf 24 "{}"'
    updated = 'ffmpeg -i "{}" -c:v libx264 -crf 30 "{}"'
    active = {"name": "sample", "command": tested}
    original_activate = preset_utils.activate_preset

    async def activate_after_edit(name, *args, **kwargs):
        active["command"] = updated
        return await original_activate(name, *args, **kwargs)

    monkeypatch.setattr(preset_utils, "get_preset", lambda *_a, **_kw: dict(active))
    monkeypatch.setattr(preset_utils, "activate_preset", activate_after_edit)
    write = AsyncMock(return_value=True)
    monkeypatch.setattr(preset_utils, "persist_override", write)
    monkeypatch.setattr(media_tools, "_ab_choices", OrderedDict({
        "abc": (time.monotonic() + 60, "sample", tested),
    }))
    monkeypatch.setattr(media_tools, "extract_callback_identity", lambda _query: (1, 1, 1, "flex_ab_abc"))
    monkeypatch.setattr(media_tools, "user_is_owner", lambda _uid: True)
    answer = AsyncMock()
    monkeypatch.setattr(media_tools, "safe_callback_answer", answer)

    await media_visuals.flex_callback(None, None)

    write.assert_not_awaited()
    answer.assert_awaited_once_with(None, "Preset changed. Run /abtest again.", show_alert=True)


@pytest.mark.asyncio
async def test_abtest_choice_can_retry_a_failed_preset_save(monkeypatch):
    tested = 'ffmpeg -i "{}" -c:v libx264 -crf 24 "{}"'
    monkeypatch.setattr(
        preset_utils, "get_preset", lambda *_a, **_kw: {"name": "sample", "command": tested}
    )
    write = AsyncMock(side_effect=[False, True])
    monkeypatch.setattr(preset_utils, "persist_override", write)
    monkeypatch.setattr(media_tools, "_ab_choices", OrderedDict({
        "abc": (time.monotonic() + 60, "sample", tested),
    }))
    monkeypatch.setattr(media_tools, "extract_callback_identity", lambda _query: (1, 1, 1, "flex_ab_abc"))
    monkeypatch.setattr(media_tools, "user_is_owner", lambda _uid: True)
    answer = AsyncMock()
    monkeypatch.setattr(media_tools, "safe_callback_answer", answer)

    await media_visuals.flex_callback(None, None)
    assert "abc" in media_tools._ab_choices
    answer.assert_awaited_once_with(None, "Could not save the preset. Try the button again.", show_alert=True)

    await media_visuals.flex_callback(None, None)
    assert "abc" not in media_tools._ab_choices
    assert write.await_count == 2
    assert answer.await_args.args == (None, "Active preset · sample")
