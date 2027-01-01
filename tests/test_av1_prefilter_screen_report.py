"""Integrity checks for the explicitly non-qualifying local prefilter screen."""
import json
from pathlib import Path


def test_prefilter_screen_preserves_scope_and_measured_comparisons():
    root = Path(__file__).resolve().parents[1] / "docs" / "research"
    report = json.loads((root / "av1-prefilter-screen.json").read_text(encoding="utf-8"))
    assert report["report_only"] is True
    assert report["production_defaults_changed"] is False
    assert report["qualification"] == "exploratory_psnr_ssim_only_not_pinned_no_vmaf_or_cambi"
    assert report["geometry"] == [1280, 720] and report["fps"] * report["seconds"] == 100
    results = {(row["source"], row["candidate"]): row for row in report["results"]}
    assert len(results) == 8 and len(report["comparisons"]) == 6
    for row in report["comparisons"]:
        ref = results[(row["source"], "x265_q26")]
        candidate = results[(row["source"], row["compared"])]
        assert ref["frames"] == candidate["frames"] == 100
        assert row["pts_exact"] is True
        assert abs(100 * (candidate["file_bytes"] / ref["file_bytes"] - 1) - row["size_pct"]) < 0.01
        assert abs(candidate["y_psnr"] - ref["y_psnr"] - row["mean_y_delta"]) < 0.00011
        assert abs(candidate["ssim"] - ref["ssim"] - row["mean_ssim_delta"]) < 0.000003
        if row["source"] == "dark_gradient":
            assert row["neg_y_1s"] == 4 and row["mean_y_delta"] < 0
        else:
            assert row["neg_y_1s"] == row["neg_ssim_1s"] == 0
    assert (root / "research_av1_prefilter_screen.py").is_file()
    assert (root / "av1-prefilter-screen.svg").is_file()
