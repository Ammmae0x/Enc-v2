# Long portrait 540×960: independent report-only AV1 preview

![Actual full-preview evidence](av1-portrait540-long-preview.svg)

The [60s frontier](av1-small-portrait-frontier.md) identified P8/Q44/T4/QPC0 as the only strict 540×960 distinct pass. These independent 600s tests exercise the actual full-preview selector, not a replacement preset.

Exact scope: native H.264 8-bit 540×960, square-pixel progressive, integer30, zero-origin, actual visual span ≥600s, full preview only; verified lossless stage to 406×720 SAR405:406. FFmpeg 8.1, same effective x265 CRF26, LP1/H4/LA8 governor and unchanged gates. Quick preview, fractional cadence, shorter or nonzero-origin sources are not admitted.

Independent neutral fixtures: testsrc 600s, contrast 0.73/brightness −0.025 between 95–452s, noise alls4 seed87261; motion testsrc2 600s. H.264 ultrafast CRF20/GOP120/2threads/yuv420p/SAR1:1. Scratch clean.

## Distinct — 3/3 full-sample gates passed

| Offset | x265 bytes | AV1 bytes | Reduction | x265 s | AV1 s | Faster | Worst VMAF | Worst SSIM | Worst PSNR Y/Cb/Cr (dB) | Weak |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|---:|
| 300 | 29407 | 27358 | 6.97% | 1.877 | 1.169 | 37.74% | +0.946 | +0.000411 | +4.045 / +4.083 / +4.210 | 0 |
| 510 | 30357 | 28821 | 5.06% | 1.578 | 1.160 | 26.48% | +0.476 | +0.000332 | +3.854 / +3.579 / +3.670 | 0 |
| 90 | 30179 | 28304 | 6.21% | 1.575 | 1.106 | 29.77% | +0.440 | +0.000342 | +3.936 / +3.729 / +3.670 | 0 |

Full preview wall 28.015s; conservative net projected saving +34.666s after probe cost. 33 media commands; 6 stage framehash tools; 3 exact reference witnesses. Source 61,438,103 bytes.

## Motion — same recipe safely rejected

90s window: 276,687→208,253B (24.73% smaller), 2.420→2.141s (11.54% faster), but worst PSNR Y −0.277dB and Cr −1.163dB. local_psnr after 7.050s; one window only, no full-quality work or later windows. Source 383,354,764B. No thresholds weakened.

Sampled observations, not a full-file quality guarantee, live Railway measurement or authorization to change active codec. [Exact reports](av1-portrait540-long-preview.jsonl).
