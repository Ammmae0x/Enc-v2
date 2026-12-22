import pytest

from bot.config import _bot
from bot.utils.analytics_utils import recommend
from bot.utils.media_profile import _recommend_preset_for_inspection


@pytest.mark.parametrize("invalid_preset", [["fast720"], {"name": "fast720"}])
def test_inspect_recommend_skips_invalid_legacy_preset(monkeypatch, invalid_preset):
    row = {"height": 720, "category": "anime", "preset": "fast720", "ssim": 0.99}
    monkeypatch.setattr(
        _bot, "encode_history",
        {"records": [dict(row, preset=invalid_preset), row, dict(row)]},
    )
    assert recommend("anime", 720, False, {"fast720"})["completed"] == 2
    recommendation = _recommend_preset_for_inspection("anime", height=720, is_hdr=False)
    assert recommendation["preset"] == "fast720"
    assert "similar" in recommendation["reason"]
