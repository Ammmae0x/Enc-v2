"""An H.264 OOM retry must bound the encoder's default and explicit lookahead."""

import shutil
import subprocess

import pytest

from bot.workers.encoders.encode import build_low_memory_command


@pytest.mark.parametrize(("options", "expected"), [
    ([], "8"),
    (["-rc-lookahead", "-1"], "8"),
    (["-rc-lookahead", "0"], "0"),
    (["-rc-lookahead", "3"], "3"),
    (["-rc-lookahead", "40"], "8"),
    (["-x264-params", "aq-mode=2:rc-lookahead=40"], "8"),
    (["-x264-params", "aq-mode=2:rc-lookahead=0"], "0"),
    (["-x264-params", "aq-mode=2:rc-lookahead=-1"], "8"),
    (["-x264-params", "aq-mode=2"], "8"),
    (["-rc-lookahead", "3", "-x264-params", "aq-mode=2:rc-lookahead=40"], "8"),
    (["-x264opts", "aq-mode=2:rc-lookahead=40"], "8"),
    (["-x264-params", "aq-mode=2:rc_lookahead=40"], "8"),
    (["-x264opts", "aq-mode=2:rc_lookahead=40"], "8"),
])
def test_oom_retry_x264_caps_effective_lookahead(options, expected):
    cmd = ["ffmpeg", "-i", "in.mkv", "-c:v", "libx264", "-preset", "medium", "-crf", "24", *options, "out.mp4"]
    tuned, changed, _ = build_low_memory_command(cmd)
    assert changed
    explicit = []
    for flag in ("-x264-params", "-x264opts"):
        if flag in tuned:
            parts = {key.replace("_", "-"): value for key, value in
                     (part.split("=", 1) for part in tuned[tuned.index(flag) + 1].split(":"))}
            assert parts["aq-mode"] == "2"
            if "rc-lookahead" in parts:
                explicit.append(parts["rc-lookahead"])
    if explicit:
        assert all(value == expected for value in explicit)
    else:
        assert tuned[tuned.index("-rc-lookahead") + 1] == expected
    assert tuned[tuned.index("-crf") + 1] == "24"
    assert tuned[tuned.index("-preset") + 1] == "medium"
    assert build_low_memory_command(tuned)[1] is False


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg required")
def test_x264_retry_actual_default_and_parameter_alias_are_bounded(tmp_path):
    for name, options in (("default", []), ("alias", ["-x264-params", "rc_lookahead=40"])):
        output = tmp_path / f"{name}.mp4"
        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "info", "-f", "lavfi", "-i",
               "testsrc2=size=128x96:rate=12:duration=1", "-c:v", "libx264", "-preset", "medium",
               "-crf", "24", *options, str(output)]
        tuned, changed, _ = build_low_memory_command(cmd)
        assert changed
        result = subprocess.run(tuned, capture_output=True, text=True, check=True, timeout=20)
        assert " rc_lookahead=8 " in result.stderr
        assert output.stat().st_size > 0
