"""Replay measured AV1 variance boost ablation without FFmpeg or network."""
import json
from pathlib import Path
from bot.utils.av1_full_scout import full_scout_decision


def test_low_variance_ablation_report():
    root = Path(__file__).resolve().parents[1] / "docs/research"
    data = json.loads((root / "av1-low-variance-ablation.json").read_text())
    prior = json.loads((root / "av1-qscale-ablation.json").read_text())
    assert data["production_defaults_changed"] is data["cgroup_1gb_validated"] is False
    assert data["raw_sha256"] == prior["raw_sha256"]
    assert data["reference_metrics"] == prior["reference"]["metrics"]
    assert data["reference_bytes"] == prior["reference"]["bytes"]
    assert data["reference_packet_bytes"] == prior["reference"]["packet_bytes"]
    assert data["baseline"]["metrics"] == prior["trials"]["q35-qscale1"]["metrics"]
    fields = data["fields"]

    def stats(rows):
        assert len(rows) == 100 and all(len(row) == len(fields) for row in rows)
        return json.dumps({"frames": [{"frameNum": i, "metrics": dict(zip(fields, row))} for i, row in enumerate(rows)]})

    assert set(data["trials"]) == {"q36.5-vb-off", "q36.5-vb-mild", "q36.5-vb-gentle"}
    for rec in data["trials"].values():
        verdict = full_scout_decision(stats(data["reference_metrics"]), stats(rec["metrics"]), 25,
                                      banding=True, dual_model=True, relative_banding=True)
        for key, val in verdict.items():
            assert rec["decision"]["quality_status" if key == "status" else key] == val
        size_ok = 0 < rec["packet_bytes"] <= rec["bytes"] <= data["reference_bytes"] and rec["packet_bytes"] <= data["reference_packet_bytes"]
        assert rec["decision"]["size_status"] == ("passed" if size_ok else "rejected")
        assert rec["decision"]["status"] == (verdict["status"] if size_ok else "rejected") == "rejected"
