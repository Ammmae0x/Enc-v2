"""Preset comparison must seek inside video, not audio-only head or tail."""
import shutil
import subprocess

import pytest

from bot.utils.media_sampling import compare_presets


@pytest.mark.parametrize("video_delay", [0, 8])
async def test_compare_presets_samples_inside_video_track(tmp_path, video_delay):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools not installed")
    source = tmp_path / "audio-tail.mp4"
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-itsoffset", str(video_delay), "-f", "lavfi", "-i", "testsrc2=s=128x96:r=24:d=4",
            "-f", "lavfi", "-i", "sine=frequency=440:d=25", "-map", "0:v", "-map", "1:a",
            "-c:v", "libx264", "-threads", "1", "-c:a", "aac", str(source),
        ], check=True, timeout=30,
    )
    presets = [
        {"name": f"crf{n}", "command": f'ffmpeg -i "{{}}" -c:v libx264 -threads 1 -crf {n} -c:a copy "{{}}" -y'}
        for n in (20, 28)
    ]
    report = await compare_presets(str(source), presets, tmp_path, duration=10, at=80)
    assert "SSIM" in report and "sample failed" not in report and "crf20" in report and "crf28" in report


async def test_real_av1_comparison_reports_tradeoffs_against_current(tmp_path):
    from bot.utils.preset_utils import BUILTIN_PRESETS

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools not installed")
    encoders = subprocess.run([ffmpeg, "-hide_banner", "-encoders"], check=True,
                              capture_output=True, text=True, timeout=10)
    if "libsvtav1" not in encoders.stdout or "libx265" not in encoders.stdout:
        pytest.skip("SVT-AV1/x265 unavailable")
    source = tmp_path / "neutral.mkv"
    subprocess.run([ffmpeg, "-v", "error", "-f", "lavfi", "-i",
                    "testsrc2=size=240x136:rate=24:duration=2",
                    "-c:v", "libx264", "-threads", "1", str(source)],
                   check=True, capture_output=True, timeout=15)
    current = 'ffmpeg -i "{}" -c:v libx265 -preset fast -crf 26 -pix_fmt yuv420p10le -g 96 -threads 2 "{}"'
    name = "av1_railway720_hq_lowmem"
    report = await compare_presets(
        str(source), [
            {"name": "current", "command": current},
            {"name": name, "command": BUILTIN_PRESETS[name]["command"]},
        ], tmp_path, duration=10, at=35,
    )
    assert "sample failed" not in report
    assert "SSIM/MB leader" in report and "Recommended Winner" not in report
    assert "Vs current sample · ΔSSIM · Speed · Size" in report
    assert any(line.startswith(name + " · ") and line.count("%") == 2
               for line in report.splitlines())
    assert "not a full encode" in report


def test_comparison_does_not_confuse_efficiency_with_matching_baseline():
    from bot.utils.media_sampling import _preset_sample_summary

    samples = [
        ("current", 0.98, 1.0, 1000),
        ("tiny", 0.80, 2.0, 200),
        ("fidelity", 0.99, 0.9, 1100),
        ("balanced", 0.98, 1.5, 800),
    ]
    lines = _preset_sample_summary(samples, length=15, current_requested=True)
    assert "SSIM/MB leader · tiny (efficiency only)" in lines
    assert "tiny · -0.180000 · +100.0% · -80.0%" in lines
    assert "fidelity · +0.010000 · -10.0% · +10.0%" in lines
    assert "balanced · +0.000000 · +50.0% · -20.0%" in lines
    assert "Not worse on all three sample metrics · balanced" in lines
    no_match = _preset_sample_summary(samples[:3], length=15, current_requested=True)
    assert "No alternative matched all three sample metrics." in no_match
    unavailable = _preset_sample_summary(samples[1:], length=15, current_requested=True)
    assert "Current sample unavailable; no baseline deltas." in unavailable
    assert all("Vs current sample" not in row for row in unavailable)
    no_baseline = _preset_sample_summary(samples[1:], length=15, current_requested=False)
    assert all("Current sample unavailable" not in row for row in no_baseline)
