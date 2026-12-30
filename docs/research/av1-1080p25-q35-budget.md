# AV1 25fps size-budget follow-up

![Measured Q35 size-budget and quality gate comparison](../images/av1-1080p25-q35-budget.svg)

The [initial 25fps holdout](av1-1080p25-holdout.md) showed SVT P9 Q38 had
25% smaller output but weaker picture fidelity. We therefore tested one
targeted Q35 candidate, using the available byte budget rather than
blindly switching the production preset.

| Recipe | Seconds | Peak RSS (KiB) | Video bytes | VMAF | SSIM | Cr PSNR | Weak frames |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| x265 CRF26 | 46.055 | 384540 | 4247520 | 94.423848 | 0.998657 | 41.368471 | reference |
| AV1 P9 Q35 tune4 | 24.529 | 277584 | 4193666 | 94.517688 | 0.998721 | 40.305341 | 109/750 |

The source was regenerated with the same deterministic neutral test pattern
and seed as the preceding holdout, so this is a paired rerun rather than an
independent content-family holdout. The container SHA differs, but the
x265 reference packet signature and all aggregate quality metrics exactly
match the previous benchmark. Source SHA-256:
`c44da2620d1a438c30a6f8ea8b0a6e2c84e2a831bcb5f8e50171a1fcb539c4fd`. Both outputs have all 750 matching timestamps;
this rerun correctly uses 25-frame one-second windows.

Q35 recovers some of the average quality while preserving almost all speed
gain. It is 46.7% faster, 27.8%
lower in peak process RSS and 1.3% smaller.
Still **reject for production expansion**: 17/30 VMAF windows are lower,
all 30 Cr PSNR windows are lower, and 109 frames lose more than 2 VMAF.
Average VMAF and SSIM gains alone cannot override local fidelity losses.
This is a synthetic local measurement, not a Railway runtime observation.

Follow-up: [per-frame phase distribution and temporal QP compression measurements](av1-25fps-phase-quality.md).
