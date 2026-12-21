"""Preset summaries describe the effective output codec, not input decoders."""

import pytest

from bot.utils.preset_utils import summarize_preset_command


@pytest.mark.parametrize(("command", "expected"), [
    ('ffmpeg -c:v h264 -i "{}" -c:v:0 libx265 -crf 22 "{}"', "libx265 | crf=22"),
    ('ffmpeg -i "{}" -c:v libx265 -c copy "{}"', "copy"),
    ('ffmpeg -i "{}" -c copy -c:v libx264 -preset fast "{}"', "libx264 | fast"),
])
def test_summary_displays_effective_output_codec(command, expected):
    assert summarize_preset_command(command) == expected
