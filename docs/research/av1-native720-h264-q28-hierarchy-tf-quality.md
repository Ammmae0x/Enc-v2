# AV1 hierarchy and temporal filtering on the Q28 challenge

![Measured hierarchy/temporal-filter frontier](av1-native720-h264-q28-hierarchy-tf-quality.svg)

![Actual decoded challenge crops](av1-native720-h264-q28-hierarchy-tf-quality-actual-crops.svg)

The previously rejected moving-pan window (native H.264 720p30 BT.709, offset 24s) is replayed against the exact x265 Q28/LA12/FT1 reference. All reference output packets, source/stage hashes, 120 aligned timestamps and color tags agree. Both filtered and original-scale VMAF V0/V1, local SSIM/Y/Cb/Cr and original full-reference CAMBI gates are unchanged. Child RSS and encoding time are measured locally, not claimed as live service memory or latency.

| Candidate | Size Δ | Local peak MiB | Original VMAF V0/V1 Δ | Weak / negative | FR CAMBI mean/worst Δ | Gate |
|---|---:|---:|---|---|---|---|
| P3-Q37.5-T1-QPC3 (H4) | +0.782% | 274.94 | +4.480/+3.265 | 2/0 | +0.00000000/+0.00000000 | Reject |
| P3-Q37.5-T1-QPC3-H3 | -18.888% | 276.65 | +3.857/+2.732 | 1/0 | +0.00000000/+0.00000000 | Reject |
| P3-Q37.5-T1-QPC3-H2 | -21.905% | 223.43 | +3.816/+2.587 | 1/0 | +0.00000000/+0.00000000 | Reject |
| P3-Q36.5-T1-QPC3-H2 | -12.393% | 223.82 | +4.173/+2.903 | 2/0 | +0.00000000/+0.00000000 | Reject |
| P3-Q36-T1-QPC3-H2 | -6.266% | 222.91 | +4.340/+3.038 | 2/0 | +0.00000000/+0.00000000 | Reject |
| P3-Q37.5-T1-QPC3-TF0-H2 | -10.629% | 224.32 | +4.076/+2.993 | 0/0 | +0.00000000/+0.00000000 | Sample pass |
| P3-Q36.5-T1-QPC3-TF0-H2 | +3.923% | 224.14 | +4.445/+3.230 | 1/0 | +0.00000000/+0.00000000 | Reject |

The Q37.5 H2 TF0 sample passes the prior challenge, while the normal H2 lower-Q candidates and the TF0 Q36.5 variant do not pass all constraints. The source-specific controlled result is not permission to activate AV1 globally. [Raw measurements](av1-native720-h264-q28-hierarchy-tf-quality.json).

## Independent H.264 detail holdout

![Two distinct controlled samples and actual decoded detail](av1-native720-h264-q28-hierarchy-tf-quality-independent.svg)

The same P3/Q37.5/H2/TF0 candidate was tested on a distinct native720 H.264 BT.709 source at offset21. Reference bytes and output packet signature, source/stage hashes and normalized timestamps match the earlier Q28 detail run. Candidate 794,423 / reference 857,248 B (-7.329%), original VMAF V0/V1 Δ +3.277/+2.548, local child RSS 332.9 → 225.1 MiB, all weak, local window and banding gates pass. The two distinct source samples are evidence to test the guarded actual preview, not a production qualification. [Raw independent measurements](av1-native720-h264-q28-hierarchy-tf-quality-independent.json).

## Actual preview control-flow check

![Bounded actual preview before/after](av1-native720-h264-q28-hierarchy-tf-quality-actual-preview.svg)

The initial candidate process exceeded the existing 30s subprocess limit, and the preview correctly returned inconclusive in 45.039s, with no completed quality windows. The opt-in candidate uses a locally measured slower quality-first recipe, so an experimental scoped 60s subprocess limit was evaluated without increasing the outer 270s deadline or changing default limits, memory gates or quality gates. Same source signature, recipe and current preview control flow. Actual result: `quality_size_sample_evidence` / `quality_size_sample_only`, 263.062s, 3 completed windows. Local headroom/watchdog/semaphore adapters are simulated; FFmpeg commands and control flow are real. This does not establish production safety. [Raw actual tool traces](av1-native720-h264-q28-hierarchy-tf-quality-actual-preview.json).

## Exact actual-window dual-model replay

![Dual model replay of all actual selected windows](av1-native720-h264-q28-hierarchy-tf-quality-dual-replay.svg)

All 7s,24s,40s windows selected by the actual preview were independently replayed using the same scoped encode command and governor, actual Q28 reference and exact source/stage/timestamp evidence. Reference and candidate byte counts must match the actual control flow for each window. Two VMAF models across both original-scale and common-filter domains are evaluated across 360 frames.

| Offset | Size Δ | Original V0/V1 Δ | Filtered V0/V1 Δ | Weak/negative | FR CAMBI Δ mean/worst | Gate |
|---:|---:|---|---|---|---|---|
| 7s | -9.275% | +3.476/+2.239 | +3.523/+2.281 | 0/0 | +0.00000000/+0.00000000 | Pass |
| 24s | -8.620% | +3.029/+2.392 | +3.069/+2.428 | 0/0 | +0.00000000/+0.00000000 | Pass |
| 40s | -13.784% | +3.379/+2.229 | +3.435/+2.256 | 0/0 | +0.00000000/+0.00000000 | Pass |

Aggregate bytes -10.756%, 3/3 windows pass. The candidate is a source-scoped, report-only preview, never an active preset or a production quality guarantee. [Raw replay evidence](av1-native720-h264-q28-hierarchy-tf-quality-dual-replay.json).
