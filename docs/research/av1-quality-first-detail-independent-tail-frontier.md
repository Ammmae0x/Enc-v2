# Independent original-detail temporal tail frontier: SVT-AV1 P4

![Actual paired quality-size and tail positions](av1-quality-first-detail-independent-tail-frontier.svg)

![Actual matched weakest decoded frame crops](av1-quality-first-independent-tail-visual.svg)

**Research only.** Same independent neutral pan/low-contrast grid/texture fixture as #1075. Source packet signature, repeated x265 reference output packet signatures, byte counts and all five means match exactly. All 720 decoded timestamps and 1280×720 square-pixel 10-bit 4:2:0 geometry match. All candidates omit denoise; original-scale fidelity target, five metrics. Strict gates unchanged, 2/8 comparisons pass. The exact decoded weak-frame indices and delta values are recorded for each full 24s run; the chart shows up to three worst examples. Actual weakest-frame visual uses matched source/reference/candidate decoded PNG pixels. Tile choice based on RGB absolute error gap, illustrative only and not local VMAF attribution.

| Candidate | Bytes | Mean VMAF | Mean SSIM | PSNR Y/Cb/Cr | Seconds | Peak FFmpeg KiB |
|---|---:|---:|---:|---|---:|---:|
| x265-Q26-standard | 5,169,545 | 91.931942 | 0.994307 | 40.7944/38.8009/38.0201 | 53.686 | 392,712 |
| x265-Q28-standard | 3,737,083 | 90.176727 | 0.992808 | 39.8886/37.8042/37.0170 | 52.303 | 375,896 |
| AV1-P4-Q34-T1-QPC3-h4-off | 4,941,124 | 94.898563 | 0.995973 | 42.6299/40.2277/39.8152 | 98.202 | 347,000 |
| AV1-P4-Q34.5-T1-QPC3-tf1-off | 4,885,908 | 94.784279 | 0.995972 | 42.5628/40.2184/39.8437 | 94.742 | 347,036 |
| AV1-P4-Q34.5-T1-QPC3-h3-off | 3,991,154 | 94.350367 | 0.995519 | 42.1863/39.5975/38.8866 | 95.769 | 317,256 |
| AV1-P4-Q37-T1-QPC3-h4-off | 3,324,193 | 93.941265 | 0.995426 | 41.8670/39.4224/38.3552 | 92.019 | 346,516 |

## Relative to x265-Q26-standard

| Candidate | Bytes Δ | Mean VMAF Δ | Weak | Worst 3 frame indices & Δ | Negative blocks V/S/Y/Cb/Cr | Gate |
|---|---:|---:|---:|---|---|---|
| AV1-P4-Q34-T1-QPC3-h4-off | -4.419% | +2.96662 | 0 | none | 0/0/0/0/0 | PASS |
| AV1-P4-Q34.5-T1-QPC3-tf1-off | -5.487% | +2.85234 | 0 | none | 0/0/0/0/0 | PASS |
| AV1-P4-Q34.5-T1-QPC3-h3-off | -22.795% | +2.41842 | 3 | #460 (-3.002), #340 (-2.290), #285 (-2.030) | 0/0/0/0/0 | REJECT |
| AV1-P4-Q37-T1-QPC3-h4-off | -35.697% | +2.00932 | 8 | #285 (-4.186), #225 (-3.928), #465 (-3.577) | 0/0/0/0/0 | REJECT |

## Relative to x265-Q28-standard

| Candidate | Bytes Δ | Mean VMAF Δ | Weak | Worst 3 frame indices & Δ | Negative blocks V/S/Y/Cb/Cr | Gate |
|---|---:|---:|---:|---|---|---|
| AV1-P4-Q34-T1-QPC3-h4-off | +32.219% | +4.72184 | 0 | none | 0/0/0/0/0 | REJECT |
| AV1-P4-Q34.5-T1-QPC3-tf1-off | +30.741% | +4.60755 | 0 | none | 0/0/0/0/0 | REJECT |
| AV1-P4-Q34.5-T1-QPC3-h3-off | +6.799% | +4.17364 | 1 | #465 (-2.104) | 0/0/0/0/0 | REJECT |
| AV1-P4-Q37-T1-QPC3-h4-off | -11.048% | +3.76454 | 1 | #465 (-3.989) | 0/0/0/0/0 | REJECT |

P4 SVT with Tune1, QPC3, LP1, lookahead8 and controlled hierarchical-levels or temporal-filter variants. Exact governed params are in the raw rows; encoder logs checked for unqualified arguments. Speed is recorded, not a pass condition. No default codec change or production admission proof. Upstream [SVT-AV1 parameter reference](https://gitlab.com/AOMediaCodec/SVT-AV1/-/blob/master/Docs/Parameters.md) provides temporal-layer and filtering option definitions; the controlled measurements, not an assumed causal claim, support the findings. [Actual crop coordinates](av1-quality-first-independent-tail-visual-crop-coordinates.json). [Raw full measured evidence, weak-frame positions and negative local block indices](av1-quality-first-detail-independent-tail-frontier.jsonl).

## Decision

- P4/Q34/H4 and P4/Q34.5/TF1 are the first strict passes on this independent pan/texture source against the effective x265 Q26 reference: all five one-second metric deltas are nonnegative and no paired decoded frame loses more than 2 VMAF. The second recipe is smaller (−5.49%) and slightly faster than the first; the first has somewhat higher mean fidelity (+2.967 VMAF). Both are substantially slower than x265 (1.83× and 1.76×), but peak process RSS is lower by about 11.6%. This is local process RSS, not total cgroup usage.
- H3 at Q34.5 is an instructive rejection: 22.8% smaller with improved average quality but exactly three weak decoded frames. Likewise the Q37 H4 recipe beats Q28 on size and every one-second metric, but frame 465 loses 3.989 VMAF. We retain the frame-tail gate rather than choosing on averages.
- These are source-specific results; neither winning recipe passes Q28 on size. Fixed-profile crosschecks on an independent full grid/text source are needed before proposing even a report-only recipe. The current runtime, fallback, Railway deployment and existing encoding settings remain unchanged.
