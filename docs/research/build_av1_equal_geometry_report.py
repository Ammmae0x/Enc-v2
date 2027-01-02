"""Build the compact replay evidence and measured SVG from local run reports."""
import argparse
import json
from pathlib import Path

FIELDS = ("vmaf", "vmaf_v1", "float_ssim", "psnr_y", "psnr_cb", "psnr_cr",
          "cambi", "cambi_source", "cambi_full_reference")
ARCHIVE = "3bd3f0fbc19de29dc1ab395ca8539cd4f202d6a95be6a7ff7a8e2ddb966f92da"
SOURCES = {
    "tractor": "2806d862f4dd48fc2f5c74848ff077ebe0489f19bcea738981cb2f6f018a6ece",
    "station2": "05d8d2c45d5ada2a181ec9e5cd2cef75acd2b70d2a3fd6413b71aa79ddbeb127",
    "rush_hour": "22e2c8f65c36662c88ad48bffe553327be0ffed4b256cda7594645752f4e2bd7",
}


def compact(rows):
    assert len(rows) == 100
    assert all(row["frameNum"] == i for i, row in enumerate(rows))
    return [[row["metrics"][f] for f in FIELDS] for row in rows]


def compact_run(run):
    return {k: run[k] for k in ("bytes", "packet_bytes", "rss_kib", "seconds")} | {
        "metrics": compact(run["metrics"])}


def assemble(dirs):
    data = {"production_defaults_changed": False, "cgroup_1gb_validated": False,
            "archive_sha256": ARCHIVE, "fields": FIELDS, "display_shape": [1920, 1080],
            "reference_shape": [1280, 720], "candidate_shape": [1280, 720],
            "fps": 25, "clips": {}}
    for path in dirs:
        for clip in sorted(path.iterdir()):
            if not (clip / "report.json").is_file():
                continue
            raw = json.loads((clip / "report.json").read_text())
            assert raw["raw_sha256"] == SOURCES[clip.name]
            assert raw["pixel_hashes_verified"] == 100
            row = data["clips"].setdefault(clip.name, {
                "raw_sha256": raw["raw_sha256"], "source_sha256": raw["source_sha256"],
                "stage_sha256": raw["stage_sha256"], "pixel_hashes_verified": 100,
                "references": {}, "trials": {},
            })
            ref = compact_run(raw["reference"])
            for tag, record in raw["trials"].items():
                assert tag not in row["trials"] and record["frame_count"] == 100
                assert raw["source_sha256"] == row["source_sha256"]
                assert raw["stage_sha256"] == row["stage_sha256"]
                refkey = next((key for key, old in row["references"].items()
                               if all(old[k] == ref[k] for k in ("bytes", "packet_bytes", "metrics"))), tag)
                row["references"].setdefault(refkey, ref)
                row["trials"][tag] = compact_run(record) | {
                    "reference_key": refkey, "reference_rss_kib": ref["rss_kib"],
                    "reference_seconds": ref["seconds"], "decision": record["decision"],
                    "frame_count": record["frame_count"],
                    "svt_av1_params": record["argv"][record["argv"].index("-svtav1-params") + 1],
                    "phase": "independent_fixed_holdout" if clip.name == "rush_hour" else "tuning",
                }
    return data


def trial_rows(data):
    for source in ("tractor", "station2", "rush_hour"):
        clip = data["clips"].get(source, {})
        for tag, tr in sorted(clip.get("trials", {}).items()):
            ref = clip["references"][tr["reference_key"]]
            decision = tr["decision"]
            yield source, tag, ref, tr, decision


def figure(data):
    rows = list(trial_rows(data))
    height = 130 + 54 * len(rows) + 54
    svg = [f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1120 {height}" font-family="system-ui,sans-serif">',
           f'<rect width="1120" height="{height}" fill="#f1f5f9"/>',
           '<rect width="1120" height="74" fill="#0f172a"/>',
           '<text x="26" y="31" font-size="22" font-weight="700" fill="white">Equal-raster AV1: savings alone are not a quality pass</text>',
           '<text x="26" y="55" font-size="13" fill="#cbd5e1">Pinned SVT-AV1 P4 LP1 · real camera clips · 720p vs 720p x265 Q26/LA14 · 100 frames each</text>',
           '<text x="26" y="104" font-size="13" font-weight="700" fill="#334155">Source / candidate</text>',
           '<text x="338" y="104" font-size="13" font-weight="700" fill="#334155">File size change</text>',
           '<text x="643" y="104" font-size="13" font-weight="700" fill="#334155">VMAF Δ v0 / v1</text>',
           '<text x="790" y="104" font-size="13" font-weight="700" fill="#334155">Weak v0/v1</text>',
           '<text x="910" y="104" font-size="13" font-weight="700" fill="#334155">Decision</text>']
    for i, (source, tag, ref, tr, d) in enumerate(rows):
        y = 118 + i * 54
        delta = 100 * (tr["bytes"]/ref["bytes"] - 1)
        weak = f'{d["weak_frames"]}/{d["secondary_vmaf"]["weak_frames"]}'
        passed = d["status"] == "full_sample_passed"
        color = "#047857" if passed else "#b91c1c"
        svg += [
            f'<rect x="16" y="{y}" width="1088" height="47" rx="6" fill="white" stroke="#dbe4ec"/>',
            f'<text x="28" y="{y+29}" font-size="14" font-weight="600" fill="#1e293b">{source} / {tag}</text>',
            f'<rect x="338" y="{y+15}" width="{min(185,abs(delta)*2.4):.1f}" height="16" rx="3" fill="{"#0284c7" if delta<=0 else "#f59e0b"}"/>',
            f'<text x="536" y="{y+29}" font-size="14" text-anchor="end" fill="#1e293b">{delta:+.2f}%</text>',
            f'<text x="643" y="{y+29}" font-size="14" fill="#1e293b">{d["mean_delta"]["vmaf"]:+.2f} / {d["mean_delta"]["vmaf_v1"]:+.2f}</text>',
            f'<text x="812" y="{y+29}" font-size="14" fill="#1e293b">{weak}</text>',
            f'<rect x="910" y="{y+8}" width="88" height="30" rx="8" fill="{color}"/>',
            f'<text x="954" y="{y+28}" font-size="13" font-weight="700" text-anchor="middle" fill="white">{"PASS" if passed else "REJECT"}</text>',
            f'<text x="1012" y="{y+28}" font-size="12" fill="#475569">CAMBI {"OK" if d["banding"]["status"] == d["relative_banding"]["status"] == "passed" else "FAIL"}</text>']
    svg += [f'<text x="26" y="{height-28}" font-size="12" fill="#475569">All gates require exact cadence, source pixels and color, no weak or negative windows, no increased FR/raw CAMBI, and no file/packet growth.</text>',
            f'<text x="26" y="{height-11}" font-size="11" fill="#475569">Short local clips only; two CPU affinity; not subjective video quality or full Railway cgroup proof.</text>', '</svg>']
    return "\n".join(svg)+"\n"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", nargs="+", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    data = assemble(args.runs)
    args.output.mkdir(parents=True, exist_ok=True)
    (args.output / "av1-equal-geometry.json").write_text(json.dumps(data, separators=(",", ":"))+"\n")
    (args.output / "av1-equal-geometry.svg").write_text(figure(data))
