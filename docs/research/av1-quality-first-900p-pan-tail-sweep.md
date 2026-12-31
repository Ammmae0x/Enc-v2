# AV1 quality-first: 900p pan-tail sweep

![Measured tail quality and size](av1-quality-first-900p-pan-tail-sweep.svg)

![Actual decoded frame 105 at common 1080p display](av1-quality-first-900p-pan-tail-sweep-actual-crops.svg)

Compare native 1080p30 source fidelity at a common display resolution for 720p x265 Q26 vs 900p bounded SVT P4, not a same-geometry codec efficiency claim. All source/reference packet signatures, frame clock, byte count, and both model means repeat exactly across sweeps. Earlier 900p rejections isolated frame 105 (3.5s). New decoded-frame witnesses show planned keyframes 0 and 120; frame 105 is not a keyframe, it is a P-picture. Spend the measured byte margin on CRF, temporal filtering strength, AC bias and dark-scene luminance bias, and test the importance of QP scaling compression. All other stated command options are in the raw data. [SVT parameter reference](https://gitlab.com/AOMediaCodec/SVT-AV1/-/blob/v4.3.0/Docs/Parameters.md).

| Recipe | Size Δ | Mean VMAF Δ V0/V1 | Weak V0/V1 | Negative 1s blocks V0/V1 | Peak KiB | Verdict |
|---|---:|---|---|---|---:|---|
| AV1-P4-Q39.25-900p | -4.561% | +5.135/+4.207 | 1/1 | 0/0 | 470,716 | Reject |
| AV1-P4-Q38.75-900p | +3.016% | +5.347/+4.446 | 0/1 | 0/0 | 471,848 | Reject |
| AV1-P4-Q40-900p-TFstrength0 | -7.368% | +4.906/+4.097 | 1/1 | 0/0 | 471,296 | Reject |
| AV1-P4-Q39.75-900p-ACbias1.25 | -8.773% | +5.013/+4.026 | 0/1 | 0/0 | 470,968 | Reject |
| AV1-P4-Q40-900p-LumaBias25 | +23.628% | +6.102/+5.265 | 0/0 | 0/0 | 472,904 | Reject |
| AV1-P4-Q40-900p-QPC0 | +56.748% | +7.091/+6.139 | 0/0 | 0/0 | 472,976 | Reject |
| AV1-P4-Q40-900p-LumaBias10 | +10.167% | +5.639/+4.790 | 0/0 | 0/0 | 471,680 | Reject |
| AV1-P4-Q40.5-900p-LumaBias15 | +8.931% | +5.618/+4.740 | 0/0 | 0/0 | 471,660 | Reject |

No speed threshold for this quality-first research; strict same-or-smaller bytes, both models, five local metrics and banding remain required. A lower CRF or aggressive bias can remove weak frames while losing the byte budget. Local FFmpeg peak does not include the bot or cgroup cache. All results are synthetic and source-scoped; no preset or deployment change. [Raw evidence](av1-quality-first-900p-pan-tail-sweep.json).
