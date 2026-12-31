# Native 720p60 H.264: recovering the Q26 weak frame with a slower preset

![Measured weak-frame recovery](av1-native720-h264-60fps-q26-p3-weak-frame-refinement.svg)

![Actual aligned decoded crops](av1-native720-h264-60fps-q26-p3-weak-frame-refinement-crops.svg)

Earlier P4 Q38.25 passed two short sources but failed the actual 48s preview at offset24: filtered VMAF V1 frame75 lost -2.180524 points despite smaller size. This test preserves the exact failed source/window and x265 Q26/LA14/FT2 reference and evaluates P3 with the unchanged hierarchy 2/T1/QPC3/TF0. All sources are controlled neutral media. We use exact PTS/stage/color, both pinned VMAF models, original and filtered local SSIM/Y/Cb/Cr and FR CAMBI.

| Source | Candidate | Size Δ | Original V0/V1 Δ | Filtered V0/V1 Δ | Weak/negative | Gate |
|---|---|---:|---|---|---|---|
| late | P3-Q38.25-T1-QPC3-TF0-H2 | -7.247% | +2.816/+2.005 | +2.862/+2.039 | 0/0 | Sample pass |
| late | P3-Q38.5-T1-QPC3-TF0-H2 | -9.513% | +2.671/+1.909 | +2.715/+1.941 | 0/0 | Sample pass |
| primary | P3-Q38.25-T1-QPC3-TF0-H2 | -4.237% | +2.807/+2.321 | +2.855/+2.385 | 0/0 | Sample pass |
| holdout | P3-Q38.25-T1-QPC3-TF0-H2 | -7.486% | +2.832/+2.073 | +2.881/+2.143 | 0/0 | Sample pass |

P3 is slower by design, not a throughput optimization. Earlier P4 was rejected; the gate has not been relaxed. The exact stage and metadata are preserved; all controlled measurements represent local child processes, not Railway total RAM or full-video production quality.

[Raw evidence](av1-native720-h264-60fps-q26-p3-weak-frame-refinement.json).

## Actual guarded Q26 preview

![Actual bounded P3 preview](av1-native720-h264-60fps-q26-p3-weak-frame-refinement-actual-preview.svg)

P3 samples measured 61–75s locally, so the explicitly opt-in research recipe was evaluated with a 120s candidate timeout and 540s maximum full deadline. Default tool limits, earlier report-only recipes (including Q28 60fps), and all memory/size/quality/source-identity gates are unchanged. Result `quality_size_sample_evidence` / `quality_size_sample_only`, 472.653s and 3 completed windows. This uses actual FFmpeg subprocesses and bot control flow; the local memory/watchdog/semaphore adapters are simulated, not Railway. [Raw preview trace](av1-native720-h264-60fps-q26-p3-weak-frame-refinement-actual-preview.json).

## Exact actual-window dual-model replay

![Dual model replay of all actual selected windows](av1-native720-h264-60fps-q26-p3-weak-frame-refinement-dual-replay.svg)

All 7s,24s,40s windows selected by the actual preview were independently replayed using the same scoped encode command and governor, actual Q26 reference and exact source/stage/timestamp evidence. Reference and candidate byte counts must match the actual control flow for each window. Two VMAF models across both original-scale and common-filter domains are evaluated across 720 frames.

| Offset | Size Δ | Original V0/V1 Δ | Filtered V0/V1 Δ | Weak/negative | FR CAMBI Δ mean/worst | Gate |
|---:|---:|---|---|---|---|---|
| 7s | -4.237% | +2.807/+2.321 | +2.855/+2.385 | 0/0 | +0.00000000/+0.00000000 | Pass |
| 24s | -7.247% | +2.816/+2.005 | +2.862/+2.039 | 0/0 | +0.00000000/+0.00000000 | Pass |
| 40s | -7.777% | +2.675/+1.851 | +2.714/+1.890 | 0/0 | +0.00000000/+0.00000000 | Pass |

Aggregate bytes -6.571%, 3/3 windows pass. Independent metric means and worst-window deltas match the combined preview within 4.44e-16 (maximum absolute difference); weak counts and local negative-window counts match exactly. The candidate is a source-scoped, report-only preview, never an active preset or a production quality guarantee. [Raw replay evidence](av1-native720-h264-60fps-q26-p3-weak-frame-refinement-dual-replay.json).
