"""Replay the real 720p equal-raster experiment; no network or FFmpeg."""
import json
from pathlib import Path

from bot.utils.av1_full_scout import full_scout_decision


def test_equal_geometry_measured_report():
    data = json.loads((Path(__file__).resolve().parents[1] /
                       "docs/research/av1-equal-geometry.json").read_text())
    assert data["production_defaults_changed"] is data["cgroup_1gb_validated"] is False
    assert data["archive_sha256"] == "3bd3f0fbc19de29dc1ab395ca8539cd4f202d6a95be6a7ff7a8e2ddb966f92da"
    assert data["reference_shape"] == data["candidate_shape"] == [1280, 720]
    assert data["display_shape"] == [1920, 1080]
    assert data["fps"] == 25
    assert set(data["clips"]) == {"tractor", "station2", "rush_hour"}
    assert data["clips"]["rush_hour"]["raw_sha256"] == "22e2c8f65c36662c88ad48bffe553327be0ffed4b256cda7594645752f4e2bd7"
    assert set(data["clips"]["rush_hour"]["trials"]) == {"q35-qmtf"}

    def stats(rows):
        assert len(rows) == 100
        assert all(len(row) == len(data["fields"]) for row in rows)
        return json.dumps({"frames": [
            {"frameNum": i, "metrics": dict(zip(data["fields"], row))}
            for i, row in enumerate(rows)
        ]})

    total = 0
    for name, clip in data["clips"].items():
        assert clip["pixel_hashes_verified"] == 100
        for tag, candidate in clip["trials"].items():
            total += 1
            reference = clip["references"][candidate["reference_key"]]
            assert candidate["frame_count"] == 100
            assert candidate["phase"] == ("independent_fixed_holdout" if name == "rush_hour" else "tuning")
            assert f'crf={tag[1:].split("-")[0]}:' in candidate["svt_av1_params"]
            assert "enable-qm=1:qm-min=2:qm-max=15:chroma-qm-min=8:enable-tf=2" in candidate["svt_av1_params"]
            replay = full_scout_decision(stats(reference["metrics"]), stats(candidate["metrics"]),
                                         25, banding=True, dual_model=True, relative_banding=True)
            saved = candidate["decision"]
            for key, value in replay.items():
                assert saved["quality_status" if key == "status" else key] == value
            size_ok = (0 < candidate["packet_bytes"] <= candidate["bytes"] <= reference["bytes"]
                       and candidate["packet_bytes"] <= reference["packet_bytes"])
            assert saved["size_status"] == ("passed" if size_ok else "rejected")
            assert saved["status"] == (replay["status"] if size_ok else "rejected")
    assert total == 7
    # The initial four higher-CRF trials are all smaller yet fail quality.
    for name in ("tractor", "station2"):
        for tag in ("q38.5-qmtf", "q40.5-qmtf"):
            trial = data["clips"][name]["trials"][tag]
            assert trial["decision"]["size_status"] == "passed"
            assert trial["decision"]["quality_status"] == "rejected"
            assert trial["decision"]["relative_banding"]["status"] == "rejected"
