"""Conservative metadata-only SoftSub output verification; no media access."""
from unittest.mock import AsyncMock

import pytest

from bot.utils import autosub_utils, media_profile


VIDEO = {"codec_type": "video", "codec_name": "hevc"}


def subtitle(*, title="Auto-Sub (EN)", language="eng", codec="subrip", handler=False):
    return {
        "codec_type": "subtitle",
        "codec_name": codec,
        "tags": {"handler_name" if handler else "title": title, "language": language},
    }


@pytest.mark.parametrize("profile,expected", [
    (None, "unverified"),
    ({}, "unverified"),
    ({"streams": []}, "unverified"),
    ({"streams": [subtitle()]}, "unverified"),
    ({"streams": [VIDEO, None]}, "unverified"),
    ({"streams": [VIDEO]}, "tag_absent"),
    ({"streams": [VIDEO, subtitle(title="Existing")]}, "tag_absent"),
    ({"streams": [VIDEO, subtitle(language="fra")]}, "tag_mismatch"),
    ({"streams": [VIDEO, subtitle(codec="hdmv_pgs_subtitle")]}, "tag_mismatch"),
    ({"streams": [VIDEO, subtitle(), subtitle()]}, "ambiguous"),
    ({"streams": [VIDEO, subtitle()]}, "matching_track_present"),
    ({"streams": [VIDEO, subtitle(codec="mov_text", handler=True)]}, "matching_track_present"),
])
def test_metadata_outcomes(profile, expected):
    assert autosub_utils.softsub_output_tag_status(profile) == expected


@pytest.mark.asyncio
async def test_delivery_reuses_available_metadata_without_new_probe(monkeypatch):
    cache = AsyncMock(return_value={"streams": [VIDEO, subtitle()]})
    probe = AsyncMock(side_effect=AssertionError("No new probe"))
    monkeypatch.setattr(media_profile, "cached_media_profile", cache)
    monkeypatch.setattr(media_profile, "probe_media_profile", probe)
    for decisions in ({}, {"auto_sub_attempt": {"mode": "hard", "status": "planned"}},
                      {"auto_sub_attempt": {"mode": "soft", "status": "not_generated"}}):
        await autosub_utils.record_softsub_output_tag(decisions, "neutral.mkv")
        assert "output_tag_status" not in decisions.get("auto_sub_attempt", {})
    cache.assert_not_awaited()
    decisions = {"auto_sub_attempt": {"mode": "soft", "status": "planned"}}
    await autosub_utils.record_softsub_output_tag(decisions, "neutral.mkv", {"streams": [VIDEO]})
    assert decisions["auto_sub_attempt"]["output_tag_status"] == "tag_absent"
    cache.assert_not_awaited()
    await autosub_utils.record_softsub_output_tag(decisions, "neutral.mkv")
    assert decisions["auto_sub_attempt"]["output_tag_status"] == "matching_track_present"
    cache.assert_awaited_once_with("neutral.mkv")
    cache.side_effect = OSError("cache unavailable")
    await autosub_utils.record_softsub_output_tag(decisions, "neutral.mkv")
    assert decisions["auto_sub_attempt"]["output_tag_status"] == "unverified"
    probe.assert_not_awaited()
