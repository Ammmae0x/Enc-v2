"""Bounded Auto-Sub history evidence, including legacy and contradictory rows."""
import pytest

from bot.utils.autosub_receipt import history_autosub_projection


@pytest.mark.parametrize("record, expected", [
    ({}, {}),
    (None, {}),
    ({"auto_sub_mode": "soft"}, {}),  # legacy label alone never proves an attempt
    ({"auto_sub_effective": {"mode": "off", "origin": "global"}},
     {"mode": "off", "origin": "global", "status": "off"}),
    ({"auto_sub_effective": {"mode": "off", "origin": "job"}},
     {"mode": "off", "origin": "job", "status": "off"}),
    ({"auto_sub_effective": {"mode": "soft", "origin": "global", "profile": "standard"}},
     {"mode": "soft", "origin": "global", "profile": "standard", "status": "unverified"}),
    ({"auto_sub_attempt": {"mode": "soft", "profile": "low_ram", "status": "planned",
                           "output_tag_status": "matching_track_present"}},
     {"mode": "soft", "profile": "low_ram", "status": "planned",
      "output_tag_status": "matching_track_present"}),
    ({"auto_sub_attempt": {"mode": "hard", "profile": "standard", "status": "planned",
                           "output_tag_status": "matching_track_present"}},
     {"mode": "hard", "profile": "standard", "status": "planned"}),
    ({"auto_sub_attempt": {"mode": "soft", "profile": "standard", "status": "not_generated",
                           "output_tag_status": "matching_track_present"}},
     {"mode": "soft", "profile": "standard", "status": "not_generated"}),
    ({"auto_sub_attempt": {"mode": "soft", "profile": "standard", "status": "planned"}},
     {"mode": "soft", "profile": "standard", "status": "planned", "output_tag_status": "unverified"}),
    ({"auto_sub_effective": {"mode": "soft", "origin": "job", "profile": "low_ram"},
      "auto_sub_attempt": {"mode": "soft", "profile": "standard", "status": "planned",
                           "output_tag_status": "matching_track_present"}},
     {"mode": "soft", "origin": "job", "profile": "low_ram", "status": "unverified"}),
    ({"auto_sub_effective": {"mode": "off", "origin": "job"},
      "auto_sub_attempt": {"mode": "soft", "profile": "standard", "status": "planned",
                           "output_tag_status": "matching_track_present"}},
     {"mode": "off", "origin": "job", "status": "unverified"}),
    ({"auto_sub_effective": {"mode": [], "origin": "global"}, "auto_sub_attempt": {}},
     {"status": "unverified"}),
    ({"auto_sub_attempt": {"mode": "soft", "profile": "standard", "status": "/private/path",
                           "output_tag_status": "matching_track_present"}},
     {"mode": "soft", "profile": "standard", "status": "unverified"}),
])
def test_history_projection_is_bounded_and_conservative(record, expected):
    assert history_autosub_projection(record) == ({"auto_sub": expected} if expected else {})


@pytest.mark.parametrize("tag", ["matching_track_present", "tag_absent", "tag_mismatch", "ambiguous", "unverified", [], "/private/path"])
def test_only_allowlisted_tags_are_exposed(tag):
    row = {"auto_sub_attempt": {
        "mode": "soft", "profile": "standard", "status": "planned", "output_tag_status": tag,
        "srt_path": "/private/sidecar.srt", "cue": "sensitive words", "error": "secret",
    }}
    result = history_autosub_projection(row)["auto_sub"]
    expected_tag = tag if isinstance(tag, str) and tag in (
        "matching_track_present", "tag_absent", "tag_mismatch", "ambiguous", "unverified"
    ) else "unverified"
    assert result == {"mode": "soft", "profile": "standard", "status": "planned",
                      "output_tag_status": expected_tag}
