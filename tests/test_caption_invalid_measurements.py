"""Caption formatting should retain valid measurements and omit unknown ones."""

import pytest

from bot.utils.caption_template import build_caption_context, render_caption_template


@pytest.mark.parametrize("bad", [float("inf"), float("-inf"), float("nan"), "N/A", True, False, -1])
def test_invalid_measurements_do_not_discard_caption(bad):
    context = build_caption_context(
        filename="Fixture.mkv",
        title="Fixture",
        season=1,
        episode=2,
        out_profile={"width": bad, "height": bad, "bit_depth": bad,
                     "duration": bad, "size_bytes": 2 << 20, "vcodec": "hevc"},
        src_profile={"duration": 65, "size_bytes": 4 << 20},
        input_bytes=bad,
        output_bytes=bad,
        encode_seconds=bad,
    )
    assert context["res"] == context["bitdepth"] == context["enc_time"] == ""
    assert context["duration"] == "01:05"
    assert context["in_size"] == "4.0 MB"
    assert context["out_size"] == "2.0 MB"
    assert context["saved_pct"] == "50.0%"
    assert render_caption_template("{title} · {vcodec}", context) == "Fixture · HEVC"


def test_unknown_duration_is_not_invented():
    context = build_caption_context(
        filename="Fixture.mkv",
        out_profile={"duration": "N/A"},
        src_profile={"duration": True},
    )
    assert context["duration"] == ""


def test_valid_numeric_strings_remain_usable():
    context = build_caption_context(
        filename="Fixture.mkv",
        out_profile={"width": "1920", "height": "1080", "bit_depth": "10",
                     "duration": "125.25", "size_bytes": "1048576"},
        input_bytes="2097152",
        encode_seconds="18",
    )
    assert context["res"] == "1080p"
    assert context["bitdepth"] == "10-bit"
    assert context["duration"] == "02:05"
    assert context["saved_pct"] == "50.0%"
    assert context["enc_time"] == "18s"
