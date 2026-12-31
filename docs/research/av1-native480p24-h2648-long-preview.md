# Long native 854×480 H.2648 integer24: independent full preview

![Actual full-preview comparison](av1-native480p24-h2648-long-preview.svg)

The [60s frontier](av1-native480p24-h2648-frontier.md) found one strict candidate, P7/Q32.5/T1/QPC2 on distinct material. This actual full-preview run validates the source-scoped proposal, not a universal encoder selection.

Scope: exact 854×480 progressive square-pixel H.2648 raw/top integer24, zero-origin, actual visual span ≥600s, full-preview only. Retains existing lossless FFV1 staging and filter, exact PTS, reference verification, source freshness, headroom, rejection/quality checks. Quick/short/other sources keep the existing recipe.

Independent neutral 600s testsrc with contrast 0.74/brightness −0.035 between 90–465s, temporal uniform noise alls=4 seed75821 and neutral testsrc2 motion. H.264 ultrafast CRF20/threads2/GOP96/yuv420p/SAR1:1. Actual x265 effective CRF26, AV1 actual governor. Two pinned cores, scratch clean in both cases.

The first harness attempt returned preview_unavailable before AV1 (stubbed geometry helper could not prove the built-in scale). Reran with exact production _scaled_dimensions and _split_top_level_commas code at 3dcae52e; no production fix or threshold change was required. The final measured rows below use those exact helpers.

## Distinct — all three full windows passed

| Offset | x265 bytes | AV1 bytes | Reduction | x265 s | AV1 s | Faster | Worst VMAF | Worst SSIM | Worst PSNR Y/Cb/Cr | Weak |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|---:|
| 90 | 32515 | 26057 | 19.86% | 2.289 | 1.439 | 37.15% | +0.127 | +0.000174 | +3.576 / +3.100 / +3.209 | 0 |
| 300 | 31851 | 26644 | 16.35% | 2.060 | 1.489 | 27.70% | +0.269 | +0.000205 | +3.483 / +3.639 / +3.573 | 0 |
| 510 | 32662 | 27368 | 16.21% | 2.010 | 1.501 | 25.36% | +0.280 | +0.000151 | +3.239 / +3.147 / +3.566 | 0 |

Source 77,991,932B; probe wall 32.052s; conservative projected net +44.412s including probe overhead; 30 actual media commands.

## Motion — same proposal rejected before quality

510s: 493,523→593,679B (+20.29%), 3.023→2.678s (11.40% faster). Rejected sample_size after 6.956s, no full quality or later windows. Source 262,213,442B.

All samples are neutral synthetic. Sampled observations, no production default, no live Railway RAM claim. [Exact reports](av1-native480p24-h2648-long-preview.jsonl).
