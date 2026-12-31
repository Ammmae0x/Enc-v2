# AV1 quality-first native H.264: current x265 Q28 frontier

![Current-reference quality frontier](av1-native720-h264-live-q28-quality-frontier.svg)

![Actual decoded detail crops](av1-native720-h264-live-q28-quality-frontier-actual-crops.svg)

Railway logs at 13:24/13:29 UTC on December 31 showed x265 Q28/LA12 with two pools and one filter thread. The source is the same controlled native720 H.264 BT.709 detail holdout used previously with Q26, now replayed with the current effective reference. Current-main preview timing flags and small-cgroup filter-thread bounds are reproduced locally. Lossless stage hashes, exact decoded PTS, color tags and reference bytes/output signature are equal across repeats. Sample-only research, not a production preset.

| Candidate | Size Δ | Original VMAF Δ V0/V1 | Filtered VMAF Δ V0/V1 | Weak/negative | FR CAMBI mean/worst Δ | Verdict |
|---|---:|---|---|---|---|---|
| P4-Q37-T1-QPC3 | +2.566% | +3.576/+2.851 | +3.626/+2.888 | 0/0 | +0.00000000/+0.00000000 | Reject |
| P3-Q36.5-T1-QPC3 | +5.447% | +4.136/+3.173 | +4.179/+3.235 | 0/0 | +0.00000000/+0.00000000 | Reject |
| P4-Q37.5-T1-QPC3 | -1.647% | +3.374/+2.692 | +3.410/+2.732 | 0/0 | +0.00000000/+0.00000000 | Sample pass |
| P3-Q37-T1-QPC3 | +0.577% | +4.028/+3.079 | +4.087/+3.134 | 0/0 | +0.00000000/+0.00000000 | Reject |
| P3-Q37.5-T1-QPC3 | -3.406% | +3.822/+2.931 | +3.870/+2.978 | 0/0 | +0.00000000/+0.00000000 | Sample pass |

The size and local quality gates remain unchanged. Results must not be generalized to other sources; additional independent windows and an actual guarded preview are required. [Raw evidence](av1-native720-h264-live-q28-quality-frontier.json).

## Independent pan challenge against current Q28

![Challenge window and actual decoded frame45 crop](av1-native720-h264-live-q28-quality-frontier-challenge.svg)

The distinct moving-pan source and exact lossless stage previously exposed a weak frame at offset24 in the Q26 actual runtime preview. Here the live Q28/LA12/FT1 reference replaces Q26, with all other stage/source evidence retained. x265 Q28 bytes 1,005,986; no global activation.

| Candidate | Size Δ | Original VMAF V0/V1 Δ | Weak/negative | FR CAMBI mean/worst Δ | Verdict |
|---|---:|---|---|---|---|
| P4-Q37.5-T1-QPC3 | +1.296% | +3.831/+2.819 | 3/0 | +0.00000000/+0.00000000 | Reject |
| P3-Q37.5-T1-QPC3 | +0.782% | +4.480/+3.265 | 2/0 | +0.00000000/+0.00000000 | Reject |

The earlier Q26 rejection remains valid; current-Q28 holdouts are not a full actual preview or production activation. [Challenge measurements](av1-native720-h264-live-q28-quality-frontier-challenge.json).
