# Independent original-detail fine frontier: P5 and P4

![Actual paired quality-size and tail positions](av1-quality-first-detail-independent-fine-p4.svg)

![Actual identical decoded texture crops](av1-quality-first-detail-independent-fine-p4-actual-crops.svg)

**Research only.** Same independent neutral pan/low-contrast grid/texture fixture as #1075. Source packet signature, repeated x265 reference output packet signatures, byte counts and all five means match exactly. All 720 decoded timestamps and 1280×720 square-pixel 10-bit 4:2:0 geometry match. All candidates omit denoise; original-scale fidelity target, five metrics. Strict gates unchanged, 0/8 comparisons pass. The exact decoded weak-frame indices and delta values are recorded for each full 24s run; the chart shows up to three worst examples. Actual crop is frame360 only and does not claim to show each weak frame.

| Candidate | Bytes | Mean VMAF | Mean SSIM | PSNR Y/Cb/Cr | Seconds | Peak FFmpeg KiB |
|---|---:|---:|---:|---|---:|---:|
| x265-Q26-standard | 5,169,545 | 91.931942 | 0.994307 | 40.7944/38.8009/38.0201 | 51.870 | 391,236 |
| x265-Q28-standard | 3,737,083 | 90.176727 | 0.992808 | 39.8886/37.8042/37.0170 | 50.657 | 373,276 |
| AV1-P5-Q34.5-T1-QPC3-off | 5,049,624 | 94.567550 | 0.995594 | 42.2993/39.9753/39.4387 | 73.231 | 338,068 |
| AV1-P4-Q35-T1-QPC3-off | 4,360,390 | 94.638351 | 0.995794 | 42.3833/39.9317/39.3274 | 97.406 | 346,824 |
| AV1-P5-Q37.5-T1-QPC3-off | 3,360,810 | 93.520136 | 0.994980 | 41.5389/39.1628/38.0118 | 61.400 | 338,188 |
| AV1-P4-Q38-T1-QPC3-off | 2,800,649 | 93.587437 | 0.995281 | 41.6040/39.1978/37.8457 | 87.904 | 346,468 |

## Relative to x265-Q26-standard

| Candidate | Bytes Δ | Mean VMAF Δ | Weak | Worst 3 frame indices & Δ | Negative blocks V/S/Y/Cb/Cr | Gate |
|---|---:|---:|---:|---|---|---|
| AV1-P5-Q34.5-T1-QPC3-off | -2.320% | +2.63561 | 3 | #225 (-2.660), #285 (-2.401), #465 (-2.107) | 0/0/0/0/0 | REJECT |
| AV1-P4-Q35-T1-QPC3-off | -15.652% | +2.70641 | 2 | #225 (-3.163), #285 (-2.319) | 0/0/0/0/0 | REJECT |
| AV1-P5-Q37.5-T1-QPC3-off | -34.988% | +1.58819 | 23 | #225 (-3.803), #285 (-3.779), #405 (-3.378) | 0/1/0/0/10 | REJECT |
| AV1-P4-Q38-T1-QPC3-off | -45.824% | +1.65550 | 21 | #225 (-5.385), #455 (-4.121), #285 (-3.373) | 0/0/0/0/22 | REJECT |

## Relative to x265-Q28-standard

| Candidate | Bytes Δ | Mean VMAF Δ | Weak | Worst 3 frame indices & Δ | Negative blocks V/S/Y/Cb/Cr | Gate |
|---|---:|---:|---:|---|---|---|
| AV1-P5-Q34.5-T1-QPC3-off | +35.122% | +4.39082 | 1 | #465 (-2.519) | 0/0/0/0/0 | REJECT |
| AV1-P4-Q35-T1-QPC3-off | +16.679% | +4.46162 | 0 | none | 0/0/0/0/0 | REJECT |
| AV1-P5-Q37.5-T1-QPC3-off | -10.069% | +3.34341 | 1 | #465 (-3.334) | 0/0/0/0/0 | REJECT |
| AV1-P4-Q38-T1-QPC3-off | -25.058% | +3.41071 | 2 | #465 (-3.618), #225 (-2.797) | 0/0/0/0/0 | REJECT |

P4/P5 SVT with Tune1, QPC3, LP1, lookahead8 and hierarchical levels4: speed is recorded, not a pass condition. No default codec change or production admission proof. [Raw full measured evidence, weak-frame positions and negative local block indices](av1-quality-first-detail-independent-fine-p4.jsonl).

**Interpretation:** Q26 P4 Q35 has the strongest near-pass here (−15.652% bytes, +2.706 VMAF, two weak decoded frames #225 and #285, all nonnegative local blocks). P5 Q34.5 reduces weak count to three but only −2.320% bytes; exact frame #465 recurs in Q28 P5 Q37.5 (−10.069% bytes, +3.343 VMAF, one weak) and P4 Q38 (−25.058%, +3.411, two weak). None pass. This locates repeatable weak-frame positions without attributing a cause to a particular encoder mode. Further P4 finer CRF and temporal-filter/hierarchical variants are being measured with exact weakest-frame crops. See upstream [SVT-AV1 parameter reference](https://gitlab.com/AOMediaCodec/SVT-AV1/-/blob/master/Docs/Parameters.md) for temporal-layer and temporal-filter controls; actual pinned encoder acceptance and measurements are required.
