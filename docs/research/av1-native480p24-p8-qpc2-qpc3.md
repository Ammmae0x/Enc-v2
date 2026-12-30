# P8 native 480p24: size and quality frontier

![Measured P8 gate results on two full neutral clips](../images/av1-native480p24-p8-qpc2-qpc3.svg)

Following [the measured P7 proposal](av1-native480p24-p7-governed.md), tested faster P8 at near-size CRF with Tune1 and QPC2/QPC3 using the same exact low-memory command governor (filter_threads=1, LP1, LA8, H4). Reference x265 effective CRF26/LA14, same source, filter, 10-bit, GOP96 and decoded PTS. Both neutral synthetic A24 and B60 from the P7 report were used. They share some source material; B adds distinct high-motion content. These are source-specific local full encodes, not Railway measurements.

The two batches used independently paired x265 runs: A QPC2 14.077s, A QPC3 13.505s (1,400,488 bytes each); B QPC2 34.647s, B QPC3 34.426s (3,467,706 bytes each). The reference packet hashes matched the earlier P7 tests. All 576/1440 PTS aligned. Negative time/size delta is reduction. All quality deltas are worst aligned one-second mean; positive is better.

| Fixture | P8 (Tune1) | Encode s | Time Δ | Size Δ | RSS MiB | Weak VMAF frames | Worst VMAF Δ | Worst SSIM Δ | Worst Y PSNR Δ | Worst Cb Δ | Worst Cr Δ |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| A | Q32.5-QPC2 | 8.396 | -40.36% | -1.66% | 161.1 | 1 | +0.06626 | +0.0001297 | +1.0747 | +0.3925 | +0.5456 |
| A | Q32.75-QPC2 | 7.846 | -44.26% | -3.73% | 159.5 | 0 | +0.01130 | +0.0001299 | +1.0108 | +0.2988 | +0.4706 |
| B | Q32.5-QPC2 | 20.399 | -41.12% | +4.94% | 163.0 | 0 | +0.05823 | -0.0000892 | +0.4564 | +0.0571 | +0.2132 |
| B | Q32.75-QPC2 | 20.212 | -41.66% | +2.63% | 161.7 | 0 | +0.00414 | -0.0001589 | +0.3743 | +0.0194 | +0.0896 |
| A | Q32.0-QPC3 | 7.778 | -42.41% | -10.22% | 160.3 | 3 | -0.11482 | -0.0000562 | +0.7234 | -0.4835 | -0.2511 |
| A | Q32.5-QPC3 | 8.093 | -40.07% | -13.52% | 159.7 | 2 | -0.27332 | -0.0001395 | +0.5517 | -0.2711 | -0.1295 |
| B | Q32.0-QPC3 | 21.090 | -38.74% | -2.66% | 163.2 | 2 | +0.22677 | -0.0002079 | +0.2556 | -0.1134 | -0.0479 |
| B | Q32.5-QPC3 | 19.615 | -43.02% | -6.89% | 161.6 | 1 | +0.01657 | -0.0003024 | +0.1373 | -0.3793 | -0.2103 |

One A candidate (Q32.75/QPC2) passes all strict metrics, size and speed. The same B candidate is 2.63% larger with five SSIM windows below reference. QPC3 compresses more, but both A and B have paired-frame/SSIM or chroma regression. No common P8 candidate satisfies the full requirements. Consequently the existing P7 report-only proposal is unchanged; faster does not mean qualified.

Reproduce the native source setup in the linked P7 report, use the same reference and change AV1 to preset 8 plus nested `crf=32.75:lp=1:lookahead=8:hierarchical-levels=4:tune=1:qp-scale-compress-strength=2`; vary CRF and QPC per table. Apply the real optional-probe low-memory governor. Compare all VMAF/SSIM/PSNR per-frame rows and aligned 24-frame windows. Do not change production defaults based on these results.
