"""A missing or malformed legacy measurement must not disable queue controls."""
import pytest

from bot.config import _bot
from bot.utils import queue_utils
from bot.utils.bot_utils import encode_info


@pytest.fixture
def pending(monkeypatch):
    items = [((1, 1), ["Active.mkv"]), ((1, 2), ["Neutral.mkv"])]
    monkeypatch.setattr(_bot, "queue", dict(items))
    monkeypatch.setattr(encode_info, "queue_id", items[0][0])
    monkeypatch.setattr(queue_utils, "_in_flight_upload_qids", set)
    return items


@pytest.mark.parametrize("legacy", [
    "N/A", float("nan"), float("inf"), -1, False, True, [], 10**400,
])
def test_unknown_metrics_leave_action_buttons_available(monkeypatch, pending, legacy):
    row = {"size_bytes": legacy, "media_seconds": legacy, "preset": "balanced"}
    monkeypatch.setattr(_bot, "queue_meta", {pending[1][0]: row})
    html, buttons = queue_utils.render_queue_item_actions("1", items=pending)
    assert "Size / Duration:" in html
    assert "<code>-</code> | <code>-</code>" in html
    assert "balanced" in html and "Neutral.mkv" in html
    assert len(buttons) == 2 and len(buttons[0]) == 2
    assert _bot.queue_meta[pending[1][0]] is row


@pytest.mark.parametrize("legacy", ["opaque metadata", ["legacy"], True])
def test_opaque_row_does_not_break_action_or_preset_picker(monkeypatch, pending, legacy):
    monkeypatch.setattr(_bot, "queue_meta", {pending[1][0]: legacy})
    from bot.utils import preset_utils
    monkeypatch.setattr(preset_utils, "load_presets", lambda: {"balanced": "fixture"})
    action, action_buttons = queue_utils.render_queue_item_actions("1", items=pending)
    preset, preset_buttons = queue_utils.render_queue_item_presets("1", items=pending)
    assert "Neutral.mkv" in action and "Default (ffmpeg.txt)" in action
    assert "<code>-</code> | <code>-</code>" in action
    assert "Preset unavailable" in preset and "Job metadata could not be read" in preset
    assert action_buttons and preset_buttons
    assert _bot.queue_meta[pending[1][0]] is legacy


@pytest.mark.parametrize("size,duration", [(1048576, 90), ("1048576", "90.5")])
def test_known_metrics_keep_existing_display(monkeypatch, pending, size, duration):
    monkeypatch.setattr(_bot, "queue_meta", {
        pending[1][0]: {"size_bytes": size, "media_seconds": duration, "priority": "2"},
    })
    html, _ = queue_utils.render_queue_item_actions("1", items=pending)
    assert "<code>1.0 MB</code> | <code>00:01:30</code>" in html
    assert "🔺 HIGH" in html
    page, _ = queue_utils.render_queue_manager_page(1, items=pending)
    assert "🔺HIGH" in page
