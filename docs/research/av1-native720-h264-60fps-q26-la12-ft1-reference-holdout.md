# Native 720p60 quality-first — observed Q26/LA12/FT1 reference holdout

Railway has multiple effective x265 configurations, so this separate reference cohort uses `CRF26`, `pools=1:frame-threads=1:rc-lookahead=12`, `-filter_threads 1` rather than the earlier Q26 LA14/FT2/pools2 preview. Controlled neutral sources, same native 720p60 H.264/BT.709 staging and exact decoded frames; no private media. P3 Q38.25 T1/QPC3/H2/TF0. Not a production preset or deployment qualification.

![Measured outcomes and actual decoded crops](av1-native720-h264-60fps-q26-la12-ft1-reference-holdout.svg)

| Source | Size Δ | Original VMAF V0/V1 Δ | Weak/negative | FR CAMBI mean/worst Δ | Gate |
|---|---:|---|---|---|---|
| motion | -3.473% | +3.114/+2.540 | 0/0 | +0.000000/+0.000000 | Pass |
| texture | -24.472% | +11.638/+8.563 | 0/0 | +0.000000/+0.000000 | Pass |

[Raw measured rows, command lines, timing and metrics](av1-native720-h264-60fps-q26-la12-ft1-reference-holdout.json). Same size/no local quality loss gates, no admission/production changes. Speed and child RSS are reported in raw evidence; they do not represent total cgroup memory.
