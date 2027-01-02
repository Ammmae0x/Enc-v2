"""Compact measured Q35 factorial data and draw the reference-anchor effect."""
import argparse
import json
import subprocess
from pathlib import Path

from build_av1_equal_geometry_report import FIELDS, ARCHIVE, SOURCES, compact
from research_av1_anchor_ablation import anchor_witness

def evidence(record, reference, types):
    paired=json.dumps({"frames":record["metrics"]})
    anchors=anchor_witness(json.dumps({"frames":reference}),paired,types)
    return {key:record[key] for key in ("bytes","packet_bytes","rss_kib","seconds","decision")} | {
        "metrics":compact(record["metrics"]),"anchors":anchors,
    }

def baseline_only(prior, ffprobe):
    run=json.loads((prior/"report.json").read_text())
    result=json.loads(subprocess.check_output(
        [str(ffprobe),"-v","error","-threads","1","-protocol_whitelist","file","-select_streams","V:0",
         "-show_frames","-show_entries","frame=pict_type,best_effort_timestamp","-of","json","-i",str(prior/"reference.mp4")],
        text=True))
    frames=result["frames"]
    assert len(frames)==100 and [int(f["best_effort_timestamp"]) for f in frames]==[i*3600 for i in range(100)]
    types=[f["pict_type"] for f in frames]
    ref=run["reference"]
    return {"raw_sha256":run["raw_sha256"],"reference_bytes":ref["bytes"],
            "reference_packet_bytes":ref["packet_bytes"],"reference_types":types,
            "reference_metrics":ref["metrics"],"reference_frame_anchor_count":sum(x!="B" for x in types),
            "baseline":run["trials"]["q35-qmtf"],"trials":{}}

def assemble(prior, factorial, ffprobe):
    data={"production_defaults_changed":False,"cgroup_1gb_validated":False,"archive_sha256":ARCHIVE,
          "fps":25,"display_shape":[1920,1080],"encode_shape":[1280,720],"fields":FIELDS,"clips":{}}
    for name in ("tractor","station2","rush_hour"):
        path=factorial/name/"report.json"
        raw=json.loads(path.read_text()) if path.is_file() else baseline_only(prior/name,ffprobe)
        assert raw["raw_sha256"]==SOURCES[name]
        ref=raw["reference_metrics"];types=raw["reference_types"]
        assert raw["reference_frame_anchor_count"]==21 and len(types)==100
        row={"raw_sha256":raw["raw_sha256"],"reference_bytes":raw["reference_bytes"],
             "reference_packet_bytes":raw["reference_packet_bytes"],
             "reference_types":types,"reference_metrics":compact(ref),
             "baseline":evidence(raw["baseline"],ref,types),"trials":{}}
        for tag,r in raw["trials"].items():
            trial=evidence(r,ref,types)
            assert trial["anchors"]==r["anchors"]
            row["trials"][tag]=trial|{"svt_params":r["svt_params"],"filter":r["filter"]}
        data["clips"][name]=row
    return data

def chart(data):
    width,height=1120,776
    svg=[f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" font-family="system-ui,sans-serif">',
         f'<rect width="{width}" height="{height}" fill="#f1f5f9"/>',
         '<rect width="1120" height="86" fill="#0f172a"/>',
         '<text x="26" y="33" font-size="22" font-weight="700" fill="white">Where Q35 AV1 loses to the x265 reference</text>',
         '<text x="26" y="59" font-size="13" fill="#cbd5e1">100 decoded frames per clip · 720p equal raster · per-frame VMAF v0 difference · actual reference frame types</text>',
         '<rect x="38" y="96" width="10" height="12" fill="#fef3c7"/><text x="56" y="107" font-size="12">x265 I/P anchor frame</text>',
         '<line x1="258" y1="102" x2="282" y2="102" stroke="#2563eb" stroke-width="2"/><text x="289" y="107" font-size="12">AV1 − x265 VMAF v0</text>',
         '<line x1="505" y1="102" x2="530" y2="102" stroke="#dc2626" stroke-dasharray="4,3"/><text x="538" y="107" font-size="12">weak-frame threshold −2</text>']
    k=data["fields"].index("vmaf")
    for i,(name,clip) in enumerate(data["clips"].items()):
        y=124+194*i
        ref=clip["reference_metrics"];cand=clip["baseline"]["metrics"];types=clip["reference_types"]
        ds=[b[k]-a[k] for a,b in zip(ref,cand)]
        lo=min(-6,min(ds)-1);hi=max(7,max(ds)+1)
        x0=82;w=876;h=130;top=y+38
        X=lambda n:x0+n*w/99
        Y=lambda d:top+h*(hi-d)/(hi-lo)
        svg.extend([f'<rect x="25" y="{y}" width="1070" height="182" rx="9" fill="white" stroke="#cbd5e1"/>',
                    f'<text x="40" y="{y+22}" font-weight="700" font-size="15" fill="#172554">{name} · weak v0 {clip["baseline"]["decision"]["weak_frames"]} / 100</text>'])
        for n,t in enumerate(types):
            if t in ("I","P"):
                svg.append(f'<rect x="{X(n)-2.1:.2f}" y="{top}" width="4.2" height="{h}" fill="#fef3c7"/>')
        for val,stroke,dash in [(0,"#64748b","2,3"),(-2,"#dc2626","4,3")]:
            svg.append(f'<line x1="{x0}" y1="{Y(val):.2f}" x2="{x0+w}" y2="{Y(val):.2f}" stroke="{stroke}" stroke-dasharray="{dash}"/>')
            svg.append(f'<text x="{x0-10}" y="{Y(val)+4:.2f}" text-anchor="end" font-size="11" fill="{stroke}">{val}</text>')
        points=" ".join(f"{X(n):.2f},{Y(d):.2f}" for n,d in enumerate(ds))
        svg.append(f'<polyline points="{points}" stroke="#2563eb" stroke-width="1.8" fill="none"/>')
        for n,d in enumerate(ds):
            if n in clip["baseline"]["anchors"]["vmaf"]["weak_indices"]:
                svg.append(f'<circle cx="{X(n):.2f}" cy="{Y(d):.2f}" r="3.1" fill="#dc2626"/>')
        anchors=clip["baseline"]["anchors"]["vmaf"]
        svg.append(f'<text x="974" y="{y+67}" font-size="13" font-weight="700" fill="#991b1b">I/P weak</text>')
        svg.append(f'<text x="974" y="{y+92}" font-size="20" font-weight="700" fill="#991b1b">{anchors["weak_reference_anchor"]}/{len(anchors["weak_indices"])}</text>')
        svg.append(f'<text x="974" y="{y+115}" font-size="12" fill="#475569">B weak {anchors["weak_reference_b"]}</text>')
    svg += ['<text x="30" y="728" font-size="13" font-weight="600" fill="#263449">Across all three baselines: all 16 primary-VMAF weak frames were at reference I/P positions (21 anchors per clip).</text>',
            '<text x="30" y="750" font-size="12" fill="#475569">Association, not causal proof. Do not tune to reference positions or weaken the gate. Temporal/filter variants measured separately.</text>','</svg>']
    return "\n".join(svg)+"\n"

if __name__=="__main__":
    p=argparse.ArgumentParser()
    p.add_argument("--prior",type=Path,required=True)
    p.add_argument("--factorial",type=Path,required=True)
    p.add_argument("--ffprobe",type=Path,required=True)
    p.add_argument("--output",type=Path,required=True)
    a=p.parse_args()
    data=assemble(a.prior,a.factorial,a.ffprobe)
    a.output.mkdir(parents=True,exist_ok=True)
    (a.output/"av1-anchor-ablation.json").write_text(json.dumps(data,separators=(",",":"))+"\n")
    (a.output/"av1-anchor-ablation.svg").write_text(chart(data))
