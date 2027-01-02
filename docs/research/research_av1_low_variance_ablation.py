"""Report-only Q36.5 QP-strength=1 low-variance preservation ablation.
Requires the previously generated Q35 report directories from research_av1_equal_geometry.py.
Rechecks source/stage identity, clock and color, and remeasures the reference exactly.
"""
import argparse
import json
import os
import subprocess
from decimal import Decimal
from pathlib import Path

import research_av1_equal_geometry as eq

lab = eq.lab
from bot.utils.av1_full_scout import full_scout_decision
from bot.utils.av1_resolution_scout import _exact_cadence, _exact_profile
from bot.utils.av1_resolution_stage import verify_retention_stage_hashes
from bot.utils.av1_resolution_preview import retention_encode_argv
from bot.utils.av1_shared_scout import quality_first_display_color_qualified

VARIANTS = (
    ("q36.5-vb-off", 0, 1),
    ("q36.5-vb-mild", 1, 1),
    ("q36.5-vb-gentle", 1, 2),
)

def frame_types(path, cwd):
    out,_ = lab.run(["ffprobe", "-v", "error", "-threads", "1", "-protocol_whitelist", "file",
                     "-select_streams", "V:0", "-show_frames", "-show_entries",
                     "frame=key_frame,pict_type,best_effort_timestamp", "-of", "json", "-i", str(path)],
                    cwd, "reference-types")
    frames=json.loads(out)["frames"]
    if len(frames)!=100 or [int(f["best_effort_timestamp"]) for f in frames]!=[i*3600 for i in range(100)]:
        raise ValueError("Reference frame type/clock mismatch")
    return [f["pict_type"] for f in frames]

def anchor_witness(reference, candidate, types):
    r=json.loads(reference)["frames"]
    c=json.loads(candidate)["frames"]
    if len(r) != 100 or len(c) != 100 or len(types) != 100 or not set(types) <= {"I","P","B"}:
        raise ValueError("Incomplete paired anchor evidence")
    result={}
    for model in ("vmaf","vmaf_v1"):
        weak=[i for i,(a,b) in enumerate(zip(r,c)) if
              Decimal(str(b["metrics"][model]))-Decimal(str(a["metrics"][model])) < -2]
        result[model]={"weak_indices":weak,"weak_reference_anchor":sum(types[i] in ("I","P") for i in weak),
                       "weak_reference_b":sum(types[i]=="B" for i in weak)}
    return result

def measure(prior, cwd):
    cwd.mkdir()
    data=json.loads((prior/"report.json").read_text())
    source,stage,ref=(prior/f"{name}.mp4" for name in ("source","stage","reference"))
    if (eq.digest(source)!=data["source_sha256"] or eq.digest(stage)!=data["stage_sha256"]
        or data["pixel_hashes_verified"] != 100 or ref.stat().st_size != data["reference"]["bytes"]):
        raise ValueError("Prior inputs changed")
    hashes=verify_retention_stage_hashes((prior/"raw.sha").read_text(),(prior/"source.sha").read_text(),fps=25)
    stage_hashes=verify_retention_stage_hashes((prior/"source.sha").read_text(),(prior/"stage.sha").read_text(),fps=25)
    if hashes!=stage_hashes or len(hashes)!=100:
        raise ValueError("Prior frame witness changed")
    sp,spts=lab.probe(source,cwd)
    stp,stpts=lab.probe(stage,cwd)
    rp,rpts=lab.probe(ref,cwd)
    if not (_exact_profile(sp,(1920,1080),"h264","yuv420p")
            and _exact_profile(stp,(1920,1080),"ffv1","yuv420p")
            and _exact_profile(rp,(1280,720),"hevc","yuv420p10le")):
        raise ValueError("Prior source or reference profile changed")
    rpack=lab.packets(ref,cwd)
    if rpack!=data["reference"]["packet_bytes"]:
        raise ValueError("Prior reference packet bytes changed")
    rscore=eq.score(stage,ref,cwd,"hevc")
    if json.loads(rscore)["frames"] != data["reference"]["metrics"]:
        raise ValueError("Reference metrics no longer exactly reproduce")
    types=frame_types(ref,cwd)
    old=data["trials"]["q35-qscale1"]
    baseline_score=json.dumps({"frames":old["metrics"]})
    result={"raw_sha256":data["raw_sha256"],"source_sha256":data["source_sha256"],"stage_sha256":data["stage_sha256"],
            "reference_bytes":ref.stat().st_size,"reference_packet_bytes":rpack,
            "reference_metrics":json.loads(rscore)["frames"],"reference_types":types,
            "reference_frame_anchor_count":sum(t!="B" for t in types),
            "baseline":{"bytes":old["bytes"],"packet_bytes":old["packet_bytes"],"rss_kib":old["rss_kib"],
                        "seconds":old["seconds"],"decision":old["decision"],"metrics":old["metrics"],
                        "anchors":anchor_witness(rscore,baseline_score,types)},
            "trials":{}}
    for tag,vb,strength in VARIANTS:
        out=cwd/(tag+".mp4")
        argv=retention_encode_argv(stage,out,candidate=True,candidate_profile="q40",**eq.OPTS)
        i=argv.index("-vf")+1
        argv[i]="scale=1280:720:flags=lanczos"
        i=argv.index("-svtav1-params")+1
        argv[i]=argv[i].replace("crf=40:","crf=36.5:",1).replace("qp-scale-compress-strength=3", "qp-scale-compress-strength=1",1)+eq.QM_TF+f":enable-variance-boost={vb}:variance-boost-strength={strength}"
        _,ct=lab.run(argv,cwd,tag)
        cp,cpts=lab.probe(out,cwd)
        if not (_exact_profile(cp,(1280,720),"av1","yuv420p10le")
                and _exact_cadence(spts,stpts,rpts,cpts,fps=25,container="mp4")
                and quality_first_display_color_qualified(sp,stp,rp,cp)):
            raise ValueError("Unqualified exact candidate")
        cpack=lab.packets(out,cwd)
        score=eq.score(stage,out,cwd,tag)
        decision=full_scout_decision(rscore,score,25,banding=True,dual_model=True,relative_banding=True)
        size_ok=out.stat().st_size<=ref.stat().st_size and cpack<=rpack
        decision["quality_status"]=decision["status"];decision["size_status"]="passed" if size_ok else "rejected"
        if not size_ok: decision["status"]="rejected"
        result["trials"][tag]={"bytes":out.stat().st_size,"packet_bytes":cpack,**ct,"decision":decision,
                                "metrics":json.loads(score)["frames"],"anchors":anchor_witness(rscore,score,types),
                                "svt_params":argv[i],"filter":argv[argv.index("-vf")+1]}
        (cwd/"report.json").write_text(json.dumps(result,indent=2))
        print(prior.name,tag,"bytes",out.stat().st_size,"status",decision["status"],
              "weak",decision["weak_frames"],decision["secondary_vmaf"]["weak_frames"],
              "banding",decision["banding"],"relative",decision["relative_banding"],
              "anchors",result["trials"][tag]["anchors"],"rss",ct,flush=True)

if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ffmpeg-dir",required=True,type=Path)
    parser.add_argument("--prior",required=True,type=Path)
    parser.add_argument("--output",required=True,type=Path)
    parser.add_argument("--clips",required=True,nargs="+",choices=("tractor","station2","rush_hour"))
    args=parser.parse_args()
    lab.FF=args.ffmpeg_dir.resolve()
    if "n8.1.3-1018-g945159fc5b-20261130" not in subprocess.check_output([str(lab.FF/"ffmpeg"),"-version"],text=True).splitlines()[0]:
        raise ValueError("Unexpected pinned FFmpeg")
    cpus=sorted(os.sched_getaffinity(0))
    if len(cpus)<2: raise ValueError("Need two logical CPUs")
    os.sched_setaffinity(0,set(cpus[:2]))
    root=args.output.resolve();root.mkdir(parents=True,exist_ok=True)
    for clip in args.clips:measure(args.prior.resolve()/clip,root/clip)
