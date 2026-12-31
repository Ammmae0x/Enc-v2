# HD quality-first combined-stage: exact three-window repeat

![Measured per-window quality and time boundary](av1-quality-first-hd-combined-three-window.svg)

The proof-bearing combined stage from [the previous experiment](av1-quality-first-single-stage-proof.md) is tested against the exact two H.264 fixtures and all six earlier offline dual-stage windows at offsets 3, 10 and 17 seconds. The original/filtered source SHA-256 witnesses, decoded frame timestamps, x265 and AV1 encoded video packet signatures, byte sizes, and five pooled metric means have to equal the prior control. The report is **not a runtime activation**: original-scale full quality and size are measured, but profile/order/shared PSNR scout time is not included.

| Family | Offset | Size Δ | Mean VMAF Δ | Weak frames | Negative 1s blocks (5 metrics) | Wall (s) | Exact paired output | Original quality-size gate |
|---|---:|---:|---:|---:|---:|---:|---|---|
| grid | 3 | -6.525% | +2.457664 | 0 | 0 | 75.841 | True | True |
| grid | 10 | -2.406% | +2.187153 | 0 | 0 | 76.853 | True | True |
| grid | 17 | -4.070% | +2.169314 | 0 | 0 | 73.214 | True | True |
| pan | 3 | -5.610% | +2.834899 | 0 | 0 | 88.324 | True | True |
| pan | 10 | -2.508% | +2.888787 | 0 | 0 | 85.129 | True | True |
| pan | 17 | -5.032% | +2.908122 | 0 | 0 | 85.238 | True | True |

## Deadline and decision

- grid: sum of measured window wall times **225.907s**; existing deadline 120s. Already exceeds the deadline before profile/order/shared PSNR scout.
- pan: sum of measured window wall times **258.690s**; existing deadline 120s. Already exceeds the deadline before profile/order/shared PSNR scout.

Do not compare old cross-session timing as an A/B speed result: lab wall performance changed. The earlier same-session reference-stage comparison remains the controlled timing witness. All fidelity/size comparisons are exact, but no runtime source scope or deadline may be relaxed from this. [Exact evidence](av1-quality-first-hd-combined-three-window.json). CPU/process RSS on local neutral fixtures is not Railway cgroup memory.
