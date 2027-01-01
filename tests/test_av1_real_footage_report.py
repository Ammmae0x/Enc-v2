"""Integrity checks for the report-only real-footage AV1, 1 GB endurance, and durability FI artifacts."""

from __future__ import annotations

import json
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from bot.utils import av1_resolution_preview, av1_resolution_stage

ROOT = Path(__file__).resolve().parents[1]
RESEARCH = ROOT / "docs" / "research"
REPORT_JSON = RESEARCH / "av1-real-footage-and-1gb-endurance.json"
REPORT_MD = RESEARCH / "av1-real-footage-and-1gb-endurance.md"
SVGS = (
    "av1-real-footage-tuning.svg",
    "av1-real-footage-holdout.svg",
    "av1-real-footage-hdr10.svg",
    "full-stack-1gb-endurance.svg",
)


def test_real_footage_report_is_report_only_and_defaults_unchanged():
    data = json.loads(REPORT_JSON.read_text(encoding="utf-8"))
    assert data["report_only"] is True
    assert data["production_defaults_changed"] is False
    assert data["owner_live_logs_provided"] is False
    assert REPORT_MD.is_file() and REPORT_MD.stat().st_size > 2000

    for name in SVGS:
        svg_path = RESEARCH / name
        assert svg_path.is_file(), name
        root = ET.parse(svg_path).getroot()
        assert root.tag.endswith("svg")

    assert av1_resolution_preview.DEFAULT_RETENTION_PROFILE == "q43.75"
    assert av1_resolution_preview.DEFAULT_RETENTION_REFERENCE == "q28-la12"
    with pytest.raises(ValueError):
        av1_resolution_stage.retention_fps(60)


def test_real_footage_strict_gates_and_sdr_hdr_separation():
    data = json.loads(REPORT_JSON.read_text(encoding="utf-8"))
    tune = data["sdr_tune_trials"]
    holdout = data["sdr_holdout_trials"]
    hdr = data["hdr10_separate_trials"]
    summary = data["summary"]

    assert summary["sdr_tune_total"] == len(tune)
    assert summary["sdr_tune_pass"] == sum(t["verdict"] == "PASS" for t in tune)
    assert summary["sdr_holdout_total"] == len(holdout)
    assert summary["sdr_holdout_pass"] == sum(t["verdict"] == "PASS" for t in holdout)
    assert summary["hdr10_separate_total"] == len(hdr)
    assert summary["hdr10_separate_pass"] == sum(t["verdict"] == "PASS" for t in hdr)

    # Disjoint clip sets between tuning and independent holdout splits
    tune_clips = {t["clip"] for t in tune}
    holdout_clips = {t["clip"] for t in holdout}
    assert tune_clips.isdisjoint(holdout_clips)

    for proof_hist in data["true_10bit_low2_hist_frame0_y"].values():
        assert len(proof_hist) == 4 and all(int(v) > 0 for v in proof_hist.values())

    for trial in tune + holdout + hdr:
        ref = trial["ref"]
        gate = trial["gate"]
        file_ok = trial["cand_file_bytes"] <= ref["file_bytes"]
        pkt_ok = trial["cand_video_packet_bytes"] <= ref["video_packet_bytes"]
        assert trial["file_ok"] is file_ok
        assert trial["pkt_ok"] is pkt_ok

        no_weak = gate["weak_frames_v0"] == 0 and gate["weak_frames_v1"] == 0
        no_neg = not any(gate["negative_windows"].values())
        band_ok = (
            gate["banding_ok"] is True
            and gate["cambi_mean_delta"] <= 0
            and gate["cambi_worst_window_delta"] <= 0
        )
        expected_q_ok = no_weak and no_neg and band_ok
        assert gate["quality_ok"] is expected_q_ok
        expected_pass = (
            file_ok
            and pkt_ok
            and trial["pts_ok"]
            and trial["color_ok"]
            and trial["shape_ok"]
            and trial["hdr_md_ok"]
            and expected_q_ok
        )
        assert trial["verdict"] == ("PASS" if expected_pass else "REJECT")

    passing = [t for t in tune if t["verdict"] == "PASS"]
    equal_geometry = [
        t for t in passing
        if t["out_shape"] == [t["ref"]["profile"]["width"], t["ref"]["profile"]["height"]]
    ]
    assert len(passing) == 3
    assert len(equal_geometry) == 2
    assert {t["clip"] for t in equal_geometry} == {"sintel_true10_24"}

    # HDR10 must never carry SDR VMAF metrics as perceptual proof
    for trial in hdr:
        assert trial["hdr_mode"] is True
        assert "vmaf" not in trial["gate"]["mean_delta"]
        assert "vmaf_v1" not in trial["gate"]["mean_delta"]


def test_continuous_10m_endurance_and_durability_bounds():
    data = json.loads(REPORT_JSON.read_text(encoding="utf-8"))

    tos10m = data["continuous_10m_trial"]
    assert tos10m is not None
    assert tos10m["duration_s"] == 600
    assert tos10m["frames_target"] == 14400
    ref10 = tos10m["reference"]
    assert ref10["packet_count"] == 14400
    assert len(tos10m["candidates"]) >= 1
    for cand in tos10m["candidates"]:
        assert cand["packet_count"] == 14400
        gate = cand["gate"]
        assert cand["pts_exact_count"] is True and ref10["pts_exact_count"] is True
        assert cand["pts_sorted_sha"] == ref10["pts_sorted_sha"]
        assert gate["scored_frames"] == 1200
        assert gate["subsample"] == 12 and gate["window_count"] == 600
        quality_ok = (
            gate["weak_frames_v0"] == 0
            and gate["weak_frames_v1"] == 0
            and not any(gate["negative_windows"].values())
            and gate["banding_ok"] is True
            and gate["cambi_mean_delta"] <= 0
            and gate["cambi_worst_window_delta"] <= 0
        )
        assert gate["quality_ok"] is quality_ok
        file_ok = cand["file_bytes"] <= ref10["file_bytes"]
        pkt_ok = cand["video_packet_bytes"] <= ref10["video_packet_bytes"]
        expected = (
            file_ok
            and pkt_ok
            and cand["pts_ok"]
            and cand["color_ok"]
            and gate["quality_ok"]
        )
        assert cand["verdict"] == ("PASS" if expected else "REJECT")

    end = data["endurance_1gb_cgroup"]
    assert end["limit_bytes"] == 1_000_000_000
    assert end["swap_limit_bytes"] == 1_000_000_000
    assert end["cpus"] == 2
    assert end["psi_available"] is False
    for name, sc in end["scenarios"].items():
        assert 0 < sc["cgroup_peak_current_b"] < end["limit_bytes"], name
        assert sc["oom"] == 0 and sc["oom_kill"] == 0, name
    x265 = end["scenarios"]["x265_720p_120s_tos"]
    svt = end["scenarios"]["svtav1_p4_900p_20s_bbb"]
    assert x265["cgroup_peak_current_b"] - x265["ffmpeg_peak_rss_b"] == 79_110_144
    assert svt["cgroup_peak_current_b"] - svt["ffmpeg_peak_rss_b"] == 62_742_528
    assert end["scenarios"]["pressure_defer_before_1237"]["detail"]["gov_state"] == "MODERATE"
    assert end["scenarios"]["pressure_defer_after_1237"]["detail"]["gov_state"] == "PRESSURE"
    assert end["scenarios"]["pressure_defer_after_1237"]["detail"]["prefetch_paused_hook_engaged"] is True
    assert "EncodeMemoryDeferred" in end["scenarios"]["pressure_defer_after_1237"]["detail"]["x265_defer_result"]

    dur = data["durability_failure_injection"]
    assert dur["sqlite_sigkill_recovery"]["status"] == "OK"
    assert dur["mongo_chunked_blob_and_conflict"]["data"]["chunks_leaked"] == 0
    assert dur["mongo_chunked_blob_and_conflict"]["data"]["save_refused_after_conflict"] is True
    soak = dur["mongo_360_mixed_lifecycle_soak"]["data"]
    assert soak["cycles"] >= 300
    assert soak["lost_jobs"] == 0
    assert soak["duplicate_deliveries"] == 0
    assert soak["lock_violations"] == 0
    assert soak["orphaned_chunks"] == 0
    assert soak["unsettled_pending"] is False
