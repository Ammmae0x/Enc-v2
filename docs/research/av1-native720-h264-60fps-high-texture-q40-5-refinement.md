# Native 720p60 high-texture Q28: correct a later-window size rejection

![Measured size and fidelity refinement](av1-native720-h264-60fps-high-texture-q40-5-refinement.svg)

![Actual aligned decoded crops](av1-native720-h264-60fps-high-texture-q40-5-refinement-crops.svg)

The earlier P4 Q41 first-window size failure was recovered by a P3 Q38.25 retry, but the actual 48-second source rejected offset24 before measuring fidelity because output grew by +4.813%. We kept the exact controlled source, stage and x265 Q28/LA12/FT1 reference; only the experimental P3 CRF was changed. Both pinned VMAF models, original and filtered local SSIM/Y/Cb/Cr, exact PTS/color, and FR CAMBI gates remain strict.

| Window | Candidate | Size Δ | Original V0/V1 Δ | Filtered V0/V1 Δ | Weak/negative | Gate |
|---|---|---:|---|---|---|---|
| Offset 24s | P3-Q39-T1-QPC3-TF0-H2 | +0.071% | +10.396/+9.916 | +10.542/+10.133 | 0/0 | Reject |
| Offset 24s | P3-Q39.5-T1-QPC3-TF0-H2 | -0.438% | +10.194/+9.226 | +10.339/+9.445 | 0/0 | Sample pass |
| Offset 7s | P3-Q39.5-T1-QPC3-TF0-H2 | -12.776% | +17.265/+12.882 | +17.386/+13.048 | 0/0 | Sample pass |
| Offset 40s | P3-Q39.5-T1-QPC3-TF0-H2 | +1.006% | +11.004/+9.328 | +11.129/+9.504 | 0/0 | Reject |
| Offset 40s | P3-Q40-T1-QPC3-TF0-H2 | +1.494% | +10.839/+8.883 | +10.993/+9.088 | 0/0 | Reject |
| Offset 40s | P3-Q40.5-T1-QPC3-TF0-H2 | -4.188% | +10.650/+8.417 | +10.792/+8.599 | 0/0 | Sample pass |
| Offset 7s | P3-Q40.5-T1-QPC3-TF0-H2 | -21.512% | +16.361/+11.525 | +16.500/+11.715 | 0/0 | Sample pass |
| Offset 24s | P3-Q40.5-T1-QPC3-TF0-H2 | -8.606% | +9.833/+8.368 | +9.989/+8.565 | 0/0 | Sample pass |

A positive byte delta, even +0.071%, is still a rejection. P3 size is not assumed monotonic with CRF: Q40 was larger than Q39.5 at late40; Q40.5 was independently measured. These are controlled samples and local process RSS/timings, not a global or Railway production guarantee. No activation or gate relaxation.

[Raw evidence](av1-native720-h264-60fps-high-texture-q40-5-refinement.json).

## Actual guarded 48s first-window retry

![Actual bounded retry](av1-native720-h264-60fps-high-texture-q40-5-refinement-actual-preview.svg)

Result `quality_size_sample_evidence` / `quality_size_sample_only`, 635.350s / 780s, 3 completed windows. The P4 Q41 first attempt uses the existing 90s candidate/420s total bound. Only a verified first-window size rejection may choose P3 Q40.5 once, with a measured proposed 150s candidate/780s overall deadline from the original start. All existing later-window, source, memory, quality and size gates remain unchanged. Actual FFmpeg and bot preview control flow used locally; semaphore/watchdog/headroom adapters simulated. [Raw preview trace](av1-native720-h264-60fps-high-texture-q40-5-refinement-actual-preview.json).

The discarded first attempt was 5,426,048 bytes in 75.232s and is included in the total wall time. All accepted windows use a single P3 recipe, never mixed evidence.

## Exact actual-window dual-model replay

![Dual model replay of all actual selected windows](av1-native720-h264-60fps-high-texture-q40-5-refinement-dual-replay.svg)

All 7s,24s,40s windows selected by the actual preview were independently replayed using the same scoped encode command and governor, actual Q28 reference and exact source/stage/timestamp evidence. Reference and candidate byte counts must match the actual control flow for each window. Two VMAF models across both original-scale and common-filter domains are evaluated across 720 frames.

| Offset | Size Δ | Original V0/V1 Δ | Filtered V0/V1 Δ | Weak/negative | FR CAMBI Δ mean/worst | Gate |
|---:|---:|---|---|---|---|---|
| 7s | -21.512% | +16.361/+11.525 | +16.500/+11.715 | 0/0 | +0.00000000/+0.00000000 | Pass |
| 24s | -8.606% | +9.833/+8.368 | +9.989/+8.565 | 0/0 | +0.00000000/+0.00000000 | Pass |
| 40s | -4.188% | +10.650/+8.417 | +10.792/+8.599 | 0/0 | +0.00000000/+0.00000000 | Pass |

Aggregate bytes -14.733%, 3/3 windows pass. Independent metric means and worst-window deltas match the combined preview within 1.78e-15 (maximum absolute difference); weak counts and local negative-window counts match exactly. The candidate is a source-scoped, report-only preview, never an active preset or a production quality guarantee. [Raw replay evidence](av1-native720-h264-60fps-high-texture-q40-5-refinement-dual-replay.json).
