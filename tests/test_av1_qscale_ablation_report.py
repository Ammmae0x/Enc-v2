"""Replay the measured AV1 temporal quantizer ablation without network or FFmpeg."""
import json
from pathlib import Path
from bot.utils.av1_full_scout import full_scout_decision


def test_qscale_ablation_report():
    root = Path(__file__).resolve().parents[1] / "docs/research"
    data = json.loads((root / "av1-qscale-ablation.json").read_text())
    prior = json.loads((root / "av1-anchor-ablation.json").read_text())["clips"]["rush_hour"]
    assert data["production_defaults_changed"] is data["cgroup_1gb_validated"] is False
    assert data["raw_sha256"] == prior["raw_sha256"]
    assert data["pixel_hashes_verified"] == 100
    ref = data["reference"]
    assert ref["metrics"] == prior["reference_metrics"]
    assert ref["bytes"] == prior["reference_bytes"] and ref["packet_bytes"] == prior["reference_packet_bytes"]
    assert data["trials"]["q35-qscale3"]["metrics"] == prior["baseline"]["metrics"]
    fields = data["fields"]

    def stats(rows):
        assert len(rows) == 100 and all(len(row) == len(fields) for row in rows)
        return json.dumps({"frames": [{"frameNum": i, "metrics": dict(zip(fields, row))} for i, row in enumerate(rows)]})

    assert set(data["trials"]) == {f"q35-qscale{i}" for i in range(4)}
    for rec in data["trials"].values():
        verdict = full_scout_decision(stats(ref["metrics"]), stats(rec["metrics"]), 25,
                                      banding=True, dual_model=True, relative_banding=True)
        for key, val in verdict.items():
            assert rec["decision"]["quality_status" if key == "status" else key] == val
        size_ok = 0 < rec["packet_bytes"] <= rec["bytes"] <= ref["bytes"] and rec["packet_bytes"] <= ref["packet_bytes"]
        assert rec["decision"]["size_status"] == ("passed" if size_ok else "rejected")
        assert rec["decision"]["status"] == (verdict["status"] if size_ok else "rejected") == "rejected"
