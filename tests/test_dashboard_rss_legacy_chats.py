"""Dashboard must retain RSS chat routing from legacy persisted records."""
from unittest.mock import Mock

import pytest

from bot.config import _bot
from bot.web import intake


@pytest.mark.parametrize(
    ("legacy_chat", "expected"),
    [
        (-100123, [-100123]),
        ("-100123:77", ["-100123:77"]),
        (None, [None]),
        ([], [None]),
        ([None, "-100123:77"], [None, "-100123:77"]),
    ],
)
async def test_rss_snapshot_normalizes_legacy_chat_without_mutation(monkeypatch, legacy_chat, expected):
    legacy = {"link": "https://example.com/rss.xml", "chat": legacy_chat}
    healthy = {"link": "https://example.com/other.xml", "chat": [None]}
    monkeypatch.setattr(_bot, "rss_dict", {"Legacy": legacy, "Healthy": healthy})
    monkeypatch.setattr(intake.preset_utils, "load_presets", Mock(return_value=[]))
    result = await intake.rss_snapshot()
    assert result["total"] == 2
    assert result["items"][0]["chat"] == expected
    assert result["items"][1]["chat"] == [None]
    assert legacy["chat"] is legacy_chat
