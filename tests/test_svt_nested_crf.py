"""Nested SVT CRF is authoritative, not a static override of a quality sweep."""
import shlex
import shutil
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from bot.config import _bot
from bot.utils import av1_probe_admission, os_utils, sample_utils, target_size, telemetry
from bot.utils.svt_rate_control import rewrite_svt_nested_crf, svt_nested_crf


TEMPLATE = ('ffmpeg -i "{}" -c:v libsvtav1 -preset 9 -crf 28 '
            '-svtav1-params lp=1:lookahead=8:tune=4:crf=33.5:aq-mode=1 "{}"')


def test_nested_crf_is_effective_and_rewrite_preserves_dictionary_order():
    argv = shlex.split(TEMPLATE)
    before = list(argv)
    assert svt_nested_crf(argv) == 33.5
    assert target_size._extract_numeric_crf(argv) == ("-crf", 33.5)
    assert target_size._extract_numeric_crf(TEMPLATE) == ("-crf", 33.5)
    assert sample_utils.parse_crftest_args("", base_template=TEMPLATE)[0] == [32, 34, 36]
    expected = "lp=1:lookahead=8:tune=4:crf=34.25:aq-mode=1"
    for output in (rewrite_svt_nested_crf(argv, 34.25),
                   target_size.replace_crf_in_command(argv, 34.25),
                   shlex.split(sample_utils.build_crf_updated_template(TEMPLATE, 34.25))):
        assert output[output.index("-svtav1-params") + 1] == expected
        assert target_size._extract_numeric_crf(output) == ("-crf", 34.25)
        assert output[output.index("-crf") + 1] == "28"
        assert output.count("{}") == 2
    assert argv == before
    trailing = ["-svtav1-params", "lp=1:aq-mode=1:crf=33.5"]
    assert rewrite_svt_nested_crf(trailing, 34.25) == [
        "-svtav1-params", "lp=1:aq-mode=1:crf=34.25"]


@pytest.mark.parametrize("args", [
    ["-svtav1-params", "crf=32:crf=38"],
    ["-svtav1-params", "crf=32", "-svtav1-params", "aq-mode=1"],
    ["-svtav1-params", "crf=NaN"],
    ["-svtav1-params", "crf=64"],
    ["-svtav1-params", "crf"],
    ["-svtav1-params:v:0", "crf=33"],
    ["-svtav1-params=crf=33"],
])
def test_ambiguous_or_bad_nested_quality_is_not_sampled(args):
    with pytest.raises(ValueError, match="SVT"):
        svt_nested_crf(args)
    with pytest.raises(ValueError, match="SVT"):
        rewrite_svt_nested_crf(args, 34)
    cmd = ["ffmpeg", "-i", "in.mkv", "-c:v", "libsvtav1", "-crf", "28", *args, "out.mkv"]
    assert target_size._extract_numeric_crf(cmd) is None


def test_plain_wrapper_and_unrelated_encoder_behavior_unchanged():
    plain = 'ffmpeg -i "{}" -c:v libsvtav1 -crf 38 -svtav1-params lp=1:lookahead=8 "{}"'
    assert svt_nested_crf(shlex.split(plain)) is None
    assert "-crf 42" in sample_utils.build_crf_updated_template(plain, 41.5)
    assert sample_utils.parse_crftest_args("", base_template=plain)[0] == [36, 38, 40]
    assert target_size._extract_numeric_crf(["ffmpeg", "-c:v", "libx265", "-crf", "26"]) == ("-crf", 26)


@pytest.mark.asyncio
async def test_target_probe_updates_nested_fractional_rate_and_keeps_order(tmp_path, monkeypatch):
    source = tmp_path / "input.mkv"
    source.touch()
    _bot.auto_cgroup_tune = False
    monkeypatch.setattr(telemetry, "read_container_memory", lambda **_: {"effective_limit_bytes": 0})
    monkeypatch.setattr(os_utils, "_helper_ffmpeg_threads", lambda: 2)
    monkeypatch.setattr(av1_probe_admission, "prepare_av1_optional_probe",
                        AsyncMock(side_effect=lambda argv: (argv, None)))
    monkeypatch.setattr(av1_probe_admission, "validate_av1_probe_output", AsyncMock())
    seen = []
    async def fake_run(argv, **kwargs):
        seen.append(list(argv))
        Path(argv[-1]).write_bytes(b"neutral")
        return 0, "", ""
    monkeypatch.setattr(target_size, "run_subprocess_exec", fake_run)
    enc_args = ["-c:v", "libsvtav1", "-preset", "9", "-svtav1-params", "lp=1:crf=33.5:aq-mode=1"]
    original = enc_args.copy()
    for q in (28, 38, 34.25):
        assert await target_size._run_probe_slices(
            str(source), enc_args, "-crf", [(0, 1)], q, str(tmp_path), "test") == 7
    assert enc_args == original
    assert [svt_nested_crf(argv) for argv in seen] == [28, 38, 34.25]
    assert [argv[argv.index("-svtav1-params") + 1] for argv in seen] == [
        "lp=1:crf=28:aq-mode=1", "lp=1:crf=38:aq-mode=1", "lp=1:crf=34.25:aq-mode=1"]
    assert all("-crf" not in argv for argv in seen)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["input.mkv"]


@pytest.mark.asyncio
async def test_real_crftest_nested_quality_sweep_varies_actual_bytes(tmp_path, monkeypatch):
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg required")
    encoders = subprocess.run([ffmpeg, "-hide_banner", "-encoders"], check=True,
                              capture_output=True, text=True, timeout=10)
    if "libsvtav1" not in encoders.stdout:
        pytest.skip("SVT-AV1 unavailable on host")
    source = tmp_path / "neutral.mkv"
    subprocess.run([ffmpeg, "-v", "error", "-f", "lavfi", "-i",
                    "testsrc2=size=240x136:rate=24:duration=2",
                    "-c:v", "libx264", "-threads", "1", str(source)],
                   check=True, capture_output=True, timeout=15)
    base = ('ffmpeg -threads 1 -i "{}" -c:v libsvtav1 -preset 9 -crf 38 '
            '-pix_fmt yuv420p10le -svtav1-params lp=1:lookahead=8:crf=33.5:aq-mode=1 -g 96 "{}"')
    real_run = sample_utils._run_crftest_encoder
    seen = []
    async def record(argv):
        seen.append(list(argv))
        return await real_run(argv)
    monkeypatch.setattr(sample_utils, "_run_crftest_encoder", record)
    report = await sample_utils.run_crftest(str(source), str(tmp_path / "work"), [28, 48],
                                           base, points=1, clip_s=2)
    assert [r["crf"] for r in report["results"]] == [28, 48]
    assert [svt_nested_crf(a) for a in seen] == [28, 48]
    assert all("-crf" not in a for a in seen)
    assert all(a[a.index("-svtav1-params") + 1].endswith(":aq-mode=1") for a in seen)
    assert report["results"][0]["sample_bytes"] > report["results"][1]["sample_bytes"] > 0
