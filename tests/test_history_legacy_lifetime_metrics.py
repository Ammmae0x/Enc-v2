"""Incomplete old lifetime records must not block history or new encodes."""

from unittest.mock import AsyncMock

from bot.config import _bot
from bot.utils import history_utils


def test_history_records_renders_valid_parts_of_legacy_cards(monkeypatch):
    monkeypatch.setattr(_bot, "encode_history", {"lifetime_records": {
        "lifetime_jobs": 5,
        "best_savings_pct": {"value": "n/a", "name": "unknown compression"},
        "best_savings_bytes": {"value": "12345", "pct": "n/a", "name": "saved.mkv"},
        "fastest_fps": {"value": "30.5", "speed_x": "n/a", "name": "fast.mkv"},
    }})
    html, _ = history_utils.format_history_records_report()
    assert "saved.mkv" in html
    assert "30.5 fps" in html and "fast.mkv" in html
    assert "unknown compression" not in html


async def test_next_encode_replaces_invalid_best_savings_measurement(monkeypatch):
    save = AsyncMock(return_value=True)
    monkeypatch.setattr(history_utils, "save2db2", save)
    monkeypatch.setattr(_bot, "encode_history", {"lifetime_records": {
        "lifetime_jobs": 5,
        "best_savings_pct": {"value": None, "name": "old.mkv"},
        "largest_input_bytes": {"value": 2000, "name": "largest.mkv"},
    }})
    await history_utils.record_encode_history(name="new.mkv", input_bytes=200, output_bytes=100, elapsed_s=10)
    lifetime = _bot.encode_history["lifetime_records"]
    assert lifetime["lifetime_jobs"] == 6
    assert lifetime["best_savings_pct"]["value"] == 50
    assert lifetime["best_savings_pct"]["name"] == "new.mkv"
    assert lifetime["largest_input_bytes"]["name"] == "largest.mkv"
    save.assert_awaited_once()
