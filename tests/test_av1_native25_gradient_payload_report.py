"""Offline replay of genuine 100-frame native25 metric and payload evidence."""
import json
from pathlib import Path

from bot.utils.av1_full_scout import full_scout_decision


def test_native25_gradient_and_payload_report():
    root = Path(__file__).resolve().parents[1] / "docs/research"
    data = json.loads((root / "av1-native25-gradient-payload.json").read_text())
    assert data["production_defaults_changed"] is data["cgroup_1gb_validated"] is False
    assert set(data["fixtures"]) == {"gradient", "noise"}

    def stats(row, domain):
        fields = data["fields"] + (data["banding_fields"] if domain == "original" else [])
        rows = row[domain + "_rows"]
        assert len(rows) == 100 and all(len(r) == len(fields) for r in rows)
        return json.dumps({"frames": [
            {"frameNum": i, "metrics": dict(zip(fields, r))} for i, r in enumerate(rows)
        ]})

    for fixture in data["fixtures"].values():
        assert fixture["frames"] == 100
        reference = fixture["trials"]["ref"]
        for tag, row in fixture["trials"].items():
            assert 0 < row["packet_bytes"] <= row["file_bytes"]
            if tag == "ref":
                continue
            for domain in ("filtered", "original"):
                banding = domain == "original"
                actual = full_scout_decision(stats(reference, domain), stats(row, domain), 25,
                                             dual_model=True, banding=banding, relative_banding=banding)
                assert actual == row[domain]
                assert actual["status"] == "rejected"

    gradient = data["fixtures"]["gradient"]["trials"]
    assert set(gradient) == {"ref", "baseline", "quality", "quality-q32", "quality-q30"}
    assert all(row["file_bytes"] < gradient["ref"]["file_bytes"]
               and row["packet_bytes"] < gradient["ref"]["packet_bytes"]
               for tag, row in gradient.items() if tag != "ref")
    # Lower CRF improves mean luma PSNR, but does not imply better banding.
    p2 = [gradient[k] for k in ("quality", "quality-q32", "quality-q30")]
    assert p2[0]["filtered"]["mean_delta"]["psnr_y"] < p2[1]["filtered"]["mean_delta"]["psnr_y"] < p2[2]["filtered"]["mean_delta"]["psnr_y"]
    peaks = [row["original"]["relative_banding"]["peak_delta"] for row in p2]
    assert 0 < peaks[0] < peaks[1] < peaks[2]

    noise = data["fixtures"]["noise"]["trials"]
    assert noise["q43"]["file_bytes"] < noise["ref"]["file_bytes"]
    assert noise["q43"]["packet_bytes"] > noise["ref"]["packet_bytes"]
