"""Replay measured, offline report rows through the current strict scout."""
import json
from pathlib import Path

from bot.utils.av1_full_scout import full_scout_decision


def test_pinned_relative_cambi_report_replays_every_measured_gate():
    path = Path(__file__).resolve().parents[1] / "docs/research/av1-pinned-relative-cambi.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["production_defaults_changed"] is False
    assert data["cgroup_1gb_validated"] is False
    assert data["archive_sha256"] == "3bd3f0fbc19de29dc1ab395ca8539cd4f202d6a95be6a7ff7a8e2ddb966f92da"
    fields = data["fields"]

    def stats(rows):
        assert len(rows) == 100
        assert all(len(row) == len(fields) for row in rows)
        return json.dumps({"frames": [
            {"frameNum": i, "metrics": dict(zip(fields, row))} for i, row in enumerate(rows)
        ]})

    for clip in data["clips"].values():
        reference = stats(clip["reference_metrics"])
        for candidate in clip["candidates"].values():
            saved = candidate["report"]
            metrics = full_scout_decision(reference, stats(candidate["metrics"]), 25,
                                          banding=True, dual_model=True, relative_banding=True)
            assert saved["frames_verified"] == 100
            for key, value in metrics.items():
                if key == "status":
                    assert value == saved["quality_status"]
                else:
                    assert saved[key] == value
            size_pass = (saved["candidate_bytes"] <= saved["reference_bytes"]
                         and saved["candidate_packet_bytes"] <= saved["reference_packet_bytes"])
            assert saved["size_status"] == ("passed" if size_pass else "rejected")
            assert saved["status"] == ("full_sample_passed" if size_pass
                                       and metrics["status"] == "full_sample_passed" else "rejected")

    moving = data["clips"]["moving_grid"]["candidates"]
    assert moving["q40"]["report"]["banding"]["status"] == "passed"
    assert moving["q40"]["report"]["relative_banding"]["peak_increased"] is True
    assert moving["q40-qmtf"]["report"]["relative_banding"]["status"] == "passed"
    assert moving["q40.5-qmtf"]["report"]["status"] == "full_sample_passed"
    assert data["clips"]["radial_dusk"]["candidates"]["q34-qmtf"]["report"]["relative_banding"]["positive_window_indices"] == [0]
