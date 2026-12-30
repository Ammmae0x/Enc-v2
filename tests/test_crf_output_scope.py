"""Quality sampling must describe the output encoder, not input decoder flags."""
import shlex

import pytest

from bot.utils import sample_utils, target_size
from bot.utils.svt_rate_control import svt_nested_crf


NESTED = ('ffmpeg -c:v hevc -threads:v 1 -i "{}" '
          '-c:v libsvtav1 -preset 9 -crf 28 '
          '-svtav1-params lp=1:lookahead=8:crf=33.5:aq-mode=1 "{}"')


def test_explicit_decoder_does_not_shadow_svt_nested_quality():
    tokens = shlex.split(NESTED)
    assert target_size._extract_vcodec_token(tokens) == "libsvtav1"
    assert target_size._detect_crf_bounds(tokens) == (28.0, 38.0, 18.0, 52.0)
    assert target_size._extract_numeric_crf(tokens) == ("-crf", 33.5)
    assert sample_utils.crftest_quality_options(NESTED) == ([32, 34, 36], 63)
    settings = sample_utils.extract_base_encoder_settings(NESTED)
    assert settings["vcodec"] == "libsvtav1"
    assert settings["thread_caps"]["decoder_threads"] == 1
    before = tokens[:tokens.index("-i") + 2]
    for cmd in (target_size.replace_crf_in_command(tokens, 34.25),
                shlex.split(sample_utils.build_crf_updated_template(NESTED, 34.25))):
        assert cmd[:cmd.index("-i") + 2] == before
        assert svt_nested_crf(cmd) == 34.25
        assert target_size._extract_numeric_crf(cmd) == ("-crf", 34.25)
        assert cmd[cmd.index("-svtav1-params") + 1].endswith("crf=34.25:aq-mode=1")


@pytest.mark.parametrize(("template", "codec", "pix_fmt"), [
    ('ffmpeg -c:v hevc -i "{}" -c:v libsvtav1 -pix_fmt yuv420p10le "{}"', "libsvtav1", "yuv420p10le"),
    ('ffmpeg -i "{}" -c copy -c:v libsvtav1 -pix_fmt:v yuv420p10le "{}"', "libsvtav1", "yuv420p10le"),
    ('ffmpeg -i "{}" -c:v libsvtav1 -c copy "{}"', "copy", None),
    ('ffmpeg -c:v h264 -i "{}" -c:v libx265 -pix_fmt yuv420p "{}"', "libx265", "yuv420p"),
])
def test_probe_settings_respect_last_output_codec(template, codec, pix_fmt):
    assert target_size._extract_vcodec_token(shlex.split(template)) == codec
    result = sample_utils.extract_base_encoder_settings(template)
    assert result["vcodec"] == codec
    assert result["pix_fmt"] == pix_fmt


def test_input_private_options_are_not_copied_to_output_probe():
    template = ('ffmpeg -c:v hevc -preset slow -pix_fmt yuv420p -crf 17 -i "{}" '
                '-c:v libsvtav1 -preset 9 -crf 38 -pix_fmt yuv420p10le "{}"')
    tokens = shlex.split(template)
    settings = sample_utils.extract_base_encoder_settings(template)
    assert settings["preset"] == "9"
    assert settings["pix_fmt"] == "yuv420p10le"
    assert target_size._extract_numeric_crf(tokens) == ("-crf", 38)
    updated = target_size.replace_crf_in_command(tokens, 40)
    i = tokens.index("-i") + 2
    assert tokens[:i] == updated[:i]
    assert target_size._extract_numeric_crf(updated) == ("-crf", 40)


def test_probe_args_with_no_input_use_output_codec_and_rate():
    args = ["-c:v", "libsvtav1", "-svtav1-params", "crf=33.5:aq-mode=1"]
    assert target_size._extract_vcodec_token(args) == "libsvtav1"
    assert target_size._extract_numeric_crf(args) == ("-crf", 33.5)
    assert target_size.replace_crf_in_command(args, 37)[-1] == "crf=37:aq-mode=1"
