"""Integrity checks for the report-only PR 3 AV1 research artifacts."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from bot.utils import av1_resolution_preview, av1_resolution_stage

ROOT = Path(__file__).resolve().parents[1]
REPORT_JSON = ROOT / "docs" / "research" / "av1-quality-60fps-difficult-cgroup.json"
REPORT_MD = ROOT / "docs" / "research" / "av1-quality-60fps-difficult-cgroup.md"
REPORT_SVG = ROOT / "docs" / "research" / "av1-quality-60fps-difficult-cgroup.svg"


def test_pr3_report_is_report_only_and_defaults_unchanged():
    data = json.loads(REPORT_JSON.read_text(encoding="utf-8"))
    assert data["report_only"] is True
    assert data["production_defaults_changed"] is False
    assert REPORT_MD.is_file() and REPORT_MD.stat().st_size > 1000
    assert REPORT_SVG.is_file() and REPORT_SVG.read_text(encoding="utf-8").startswith("<svg ")

    # Production defaults and retention_fps scope must remain untouched.
    assert av1_resolution_preview.DEFAULT_RETENTION_PROFILE == "q43.75"
    assert av1_resolution_preview.DEFAULT_RETENTION_REFERENCE == "q28-la12"
    with pytest.raises(ValueError):
        av1_resolution_stage.retention_fps(60)


def test_pr3_strict_gate_decisions_and_true10bit_proof_are_consistent():
    data = json.loads(REPORT_JSON.read_text(encoding="utf-8"))
    sources = data["sources"]
    names = [s["name"] for s in sources]
    assert names == [
        "60fps_motion",
        "fine_texture",
        "dark_gradient",
        "film_grain",
        "low_bitrate",
        "hdr10_true10bit_tagged",
    ]
    total = 0
    passed = 0
    for src in sources:
        ref = src["reference"]
        assert ref["bytes"] > 0 and ref["packet_bytes"] > 0
        if src["name"] in ("dark_gradient", "film_grain", "hdr10_true10bit_tagged"):
            hist = src["source_proof"]["decoded_low2_hist_frame0_y"]
            assert len(hist) == 4 and all(v > 0 for v in hist)
        for cand in src["candidates"]:
            total += 1
            gate = cand["gate"]
            file_ok = cand["candidate_bytes"] <= ref["bytes"]
            pkt_ok = cand["candidate_packet_bytes"] <= ref["packet_bytes"]
            assert cand["file_size_ok"] is file_ok
            assert cand["packet_size_ok"] is pkt_ok
            no_weak = gate["weak_frames"] == 0 and gate["secondary_vmaf"]["weak_frames"] == 0
            no_neg = not any(gate["negative_second_windows"].values())
            band_ok = (
                gate["banding"]["status"] == "passed"
                and gate["banding"]["mean_delta"] <= 0
                and gate["banding"]["worst_second_delta"] <= 0
            )
            cg = cand["color_geometry"]
            expected_pass = (
                gate["status"] == "full_sample_passed"
                and no_weak
                and no_neg
                and band_ok
                and file_ok
                and pkt_ok
                and cand["pts_exact_ok"]
                and cg["dims_and_sar_ok"]
                and cg["color_continuity_ok"]
            )
            assert cand["strict_decision"] == ("PASS" if expected_pass else "REJECT")
            if expected_pass:
                passed += 1
    assert (total, passed) == (14, 2)


def test_pr3_docker_1gb_cgroup_endurance_bounds():
    data = json.loads(REPORT_JSON.read_text(encoding="utf-8"))
    end = data["endurance_1gb_cgroup"]
    assert end["memory_limit_bytes"] == 1_000_000_000
    assert end["memory_swap_limit_bytes"] == 1_000_000_000
    assert end["frames"] == 900 and end["fps"] == 30
    runs = {r["label"]: r for r in end["runs"]}
    assert set(runs) == {
        "x265_ref_q26_la14_720p",
        "svtav1_p4_h4_q40_900p",
        "svtav1_p4_h4_q38_5_900p",
    }
    for run in runs.values():
        assert run["docker_rc"] == 0
        assert run["ffmpeg_rc"] == 0
        assert run["output_bytes"] > 0
        assert 0 < run["memory_peak_bytes"] < end["memory_limit_bytes"]
        assert run["memory_events"]["oom"] == 0
        assert run["memory_events"]["oom_kill"] == 0
        assert run["wall_s"] > 0 and run["cpu_total_s"] > 0
