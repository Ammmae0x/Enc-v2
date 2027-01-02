"""Replay real natural-footage metrics without invoking FFmpeg or fetching media."""
import json
from pathlib import Path

from bot.utils.av1_full_scout import full_scout_decision


def test_natural_holdout_denies_unproven_advantage():
    path = Path(__file__).resolve().parents[1] / "docs/research/av1-natural-relative-cambi.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["production_defaults_changed"] is False
    assert data["cgroup_1gb_validated"] is False
    assert set(data["clips"]) == {"tractor", "station2"}
    assert data["archive_sha256"] == "3bd3f0fbc19de29dc1ab395ca8539cd4f202d6a95be6a7ff7a8e2ddb966f92da"
    assert data["clips"]["tractor"]["raw_sha256"] == "2806d862f4dd48fc2f5c74848ff077ebe0489f19bcea738981cb2f6f018a6ece"
    assert data["clips"]["station2"]["raw_sha256"] == "05d8d2c45d5ada2a181ec9e5cd2cef75acd2b70d2a3fd6413b71aa79ddbeb127"
    fields = data["fields"]

    def stats(rows):
        assert len(rows) == 100
        assert all(len(row) == len(fields) for row in rows)
        return json.dumps({"frames": [
            {"frameNum": i, "metrics": dict(zip(fields, row))} for i, row in enumerate(rows)
        ]})

    counts = {"fixed_holdout": 0, "post_holdout_tuning": 0}
    for clip in data["clips"].values():
        reference = stats(clip["reference_metrics"])
        for candidate in clip["candidates"].values():
            counts[candidate["phase"]] += 1
            saved = candidate["report"]
            replay = full_scout_decision(reference, stats(candidate["metrics"]), 25,
                                         banding=True, dual_model=True, relative_banding=True)
            assert saved["frames_verified"] == 100
            for key, value in replay.items():
                assert saved["quality_status" if key == "status" else key] == value
            assert saved["candidate_bytes"] <= saved["reference_bytes"]
            assert saved["candidate_packet_bytes"] <= saved["reference_packet_bytes"]
            assert saved["size_status"] == "passed"
            assert saved["status"] == saved["quality_status"] == "rejected"
    assert counts == {"fixed_holdout": 4, "post_holdout_tuning": 2}
    tractor = data["clips"]["tractor"]["candidates"]["q40.5-qmtf"]["report"]
    assert tractor["weak_frames"] == 10 and tractor["secondary_vmaf"]["weak_frames"] == 1
    assert tractor["banding"]["status"] == "passed"
    assert tractor["relative_banding"]["positive_window_indices"] == [0, 1, 2, 3]
    station = data["clips"]["station2"]["candidates"]["q35-qmtf"]["report"]
    assert station["weak_frames"] == station["secondary_vmaf"]["weak_frames"] == 0
    assert station["banding"]["status"] == "rejected"
