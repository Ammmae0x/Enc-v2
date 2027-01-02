"""Replay exact metric and anchor evidence from the real Q35 ablation."""
import json
from decimal import Decimal
from pathlib import Path

from bot.utils.av1_full_scout import full_scout_decision


def test_anchor_ablation_report():
    root=Path(__file__).resolve().parents[1]
    data=json.loads((root/"docs/research/av1-anchor-ablation.json").read_text())
    assert data["production_defaults_changed"] is data["cgroup_1gb_validated"] is False
    assert data["display_shape"] == [1920,1080] and data["encode_shape"] == [1280,720]
    assert data["fps"] == 25
    assert set(data["clips"]) == {"tractor","station2","rush_hour"}
    fields=data["fields"]

    def stats(rows):
        assert len(rows)==100 and all(len(row)==len(fields) for row in rows)
        return json.dumps({"frames":[{"frameNum":i,"metrics":dict(zip(fields,row))}
                                     for i,row in enumerate(rows)]})

    totals={"vmaf":[0,0],"vmaf_v1":[0,0]}
    count=0
    for name,clip in data["clips"].items():
        types=clip["reference_types"]
        assert len(types)==100 and set(types)<={"I","P","B"}
        assert sum(t!="B" for t in types)==21 and types[0]=="I"
        assert len(clip["trials"])==(0 if name=="station2" else 3)
        ref=clip["reference_metrics"]
        for tag,record in {"baseline":clip["baseline"],**clip["trials"]}.items():
            count+=1
            cand=record["metrics"]
            replay=full_scout_decision(stats(ref),stats(cand),25,banding=True,dual_model=True,relative_banding=True)
            saved=record["decision"]
            for key,value in replay.items():
                assert saved["quality_status" if key=="status" else key]==value
            size_ok=(0<record["packet_bytes"]<=record["bytes"]<=clip["reference_bytes"]
                     and record["packet_bytes"]<=clip["reference_packet_bytes"])
            assert saved["size_status"]==("passed" if size_ok else "rejected")
            assert saved["status"]==(replay["status"] if size_ok else "rejected")
            for model in totals:
                j=fields.index(model)
                weak=[i for i,(a,b) in enumerate(zip(ref,cand))
                      if Decimal(str(b[j]))-Decimal(str(a[j])) < -2]
                anchor=sum(types[i]!="B" for i in weak)
                assert record["anchors"][model]=={
                    "weak_indices":weak,"weak_reference_anchor":anchor,"weak_reference_b":len(weak)-anchor,
                }
                if tag=="baseline":
                    totals[model][0]+=anchor
                    totals[model][1]+=len(weak)
    assert count==9
    assert totals=={"vmaf":[16,16],"vmaf_v1":[7,9]}
