"""Validate the synthetic slice-thread report arithmetic and exact metric witnesses."""
import json
import math
from pathlib import Path
from statistics import mean


def test_slice_thread_report_is_source_scoped_and_does_not_change_defaults():
    d = json.loads((Path(__file__).resolve().parents[1] / "docs/research/quality-slice-thread-screen.json").read_text())
    assert d["production_defaults_changed"] is False
    assert d["ffmpeg"] == "7.1.6"
    assert d["affinity_cpus"] == 2
    assert d["metric_window_s"] * d["metric_fps"] == 60
    timing = d["timing_runs"]
    one = [r for r in timing if r["mode"] == "one"]
    sliced = [r for r in timing if r["mode"] == "two_slice"]
    default = [r for r in timing if r["mode"] == "two_default"]
    assert len(one) == len(sliced) == 2 and len(default) == 1
    assert len({(r["ssim"], r["psnr"]) for r in timing}) == 1
    assert math.isclose(100 * (mean(r["seconds"] for r in sliced) / mean(r["seconds"] for r in one) - 1), -27.2607, abs_tol=0.001)
    assert math.isclose((max(r["peak_kib"] for r in sliced) - max(r["peak_kib"] for r in one)) / 1024, 1.74609375)
    for slices, expected in [(1, -0.5409), (4, -18.6428)]:
        a, b = [r for r in d["stats_replay"] if r["slices"] == slices]
        assert (a["mode"], b["mode"]) == ("one", "two_slice")
        assert a["rows"] == b["rows"] == 60
        assert (a["ssim_hash"], a["psnr_hash"]) == (b["ssim_hash"], b["psnr_hash"])
        assert (a["ssim"], a["psnr"]) == (b["ssim"], b["psnr"])
        assert math.isclose(100 * (b["seconds"] / a["seconds"] - 1), expected, abs_tol=0.001)
