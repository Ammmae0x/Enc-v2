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


@pytest.mark.parametrize(("params", "wrapper", "expected"), [
    ("lp=1:crf=33.5:aq-mode=1", "-crf 28", "libsvtav1 | crf=33.5 | 9"),
    ("lp=1:crf=42.25", "", "libsvtav1 | crf=42.25 | 9"),
    ("lp=1:lookahead=8", "-crf 38", "libsvtav1 | crf=38 | 9"),
    ("crf=33:crf=38", "-crf 28", "libsvtav1 | crf=unverified | 9"),
    ("crf=NaN", "-crf 28", "libsvtav1 | crf=unverified | 9"),
])
def test_summary_reports_effective_nested_svt_quality(params, wrapper, expected):
    cmd = f'ffmpeg -i "{{}}" -c:v libsvtav1 -preset 9 {wrapper} -svtav1-params {params} "{{}}"'
    assert summarize_preset_command(cmd) == expected
