# Native 720p60 AV1 quality frontier against x265 Q28

![Measured quality frontier](av1-native720-h264-60fps-q28-quality-frontier.svg)

![Actual aligned crops](av1-native720-h264-60fps-q28-quality-frontier-crops.svg)

The Railway reference observed at 15:59 UTC was x265 fast Q28/LA12/filter threads 1. Each sample uses exact native progressive H.264 8-bit BT.709, 240 aligned frames, same stage and both pinned VMAF models in original and shared-filter domains, local SSIM/Y/Cb/Cr and original FR CAMBI. This is controlled media and local child-process memory, not production qualification.

| Source | Candidate | Size Δ | Original V0/V1 Δ | Filtered V0/V1 Δ | Weak/local negative | Gate |
|---|---|---:|---|---|---|---|
| primary | P4-Q40-T1-QPC3-TF0-H2 | +10.048% | +4.057/+3.386 | +4.114/+3.437 | 0/0 | Reject |
| primary | P4-Q41-T1-QPC3-TF0-H2 | -1.509% | +3.485/+2.817 | +3.537/+2.864 | 0/0 | Sample pass |
| holdout | P4-Q41-T1-QPC3-TF0-H2 | -0.530% | +3.549/+2.799 | +3.600/+2.884 | 0/0 | Sample pass |
| holdout | P4-Q41.5-T1-QPC3-TF0-H2 | -5.215% | +3.462/+2.663 | +3.514/+2.735 | 0/0 | Sample pass |

P4 Q41 is the highest quality tested common candidate meeting size parity on both samples. Q40 increases primary size by 10.048%; Q41.5 is a smaller independent candidate but has not been tested on the primary sample. All accepted sample FR CAMBI mean/worst deltas are zero. The Q41 local child memory is 219 MiB against approximately 333–334 MiB for x265, but the encode is slower.

[Raw sample evidence](av1-native720-h264-60fps-q28-quality-frontier.json).

## Actual guarded Q28 preview

![Actual bounded P4 preview](av1-native720-h264-60fps-q28-quality-frontier-actual-preview.svg)

P4 samples measured 34–36s locally, so the explicitly opt-in research recipe was evaluated with a 90s candidate timeout and 420s maximum full deadline. Default tool limits, earlier 30fps report-only recipes, and all memory/size/quality/source-identity gates are unchanged. Result `quality_size_sample_evidence` / `quality_size_sample_only`, 358.940s and 3 completed windows. This uses actual FFmpeg subprocesses and bot control flow; the local memory/watchdog/semaphore adapters are simulated, not Railway. [Raw preview trace](av1-native720-h264-60fps-q28-quality-frontier-actual-preview.json).

## Exact actual-window dual-model replay

![Dual model replay of all actual selected windows](av1-native720-h264-60fps-q28-quality-frontier-dual-replay.svg)

All 7s,24s,40s windows selected by the actual preview were independently replayed using the same scoped encode command and governor, actual Q28 reference and exact source/stage/timestamp evidence. Reference and candidate byte counts must match the actual control flow for each window. Two VMAF models across both original-scale and common-filter domains are evaluated across 720 frames.

| Offset | Size Δ | Original V0/V1 Δ | Filtered V0/V1 Δ | Weak/negative | FR CAMBI Δ mean/worst | Gate |
|---:|---:|---|---|---|---|---|
| 7s | -1.509% | +3.485/+2.817 | +3.537/+2.864 | 0/0 | +0.00000000/+0.00000000 | Pass |
| 24s | -1.069% | +3.584/+2.711 | +3.631/+2.760 | 0/0 | +0.00000000/+0.00000000 | Pass |
| 40s | -3.725% | +3.223/+2.411 | +3.268/+2.436 | 0/0 | +0.00000000/+0.00000000 | Pass |

Aggregate bytes -2.160%, 3/3 windows pass. Independent metric means and worst-window deltas match the combined preview within 4.44e-16 (maximum absolute difference); weak counts and local negative-window counts match exactly. The candidate is a source-scoped, report-only preview, never an active preset or a production quality guarantee. [Raw replay evidence](av1-native720-h264-60fps-q28-quality-frontier-dual-replay.json).
