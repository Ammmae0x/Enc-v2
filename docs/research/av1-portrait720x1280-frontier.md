# 720×1280 portrait downscale: strict AV1 candidate frontier

![Ten measured candidate outcomes](av1-portrait720x1280-frontier.svg)

## Scope

Two independent neutral 60s H.264 8-bit 720×1280 integer-30 sources resized to 406×720 using the existing Lanczos/HQDN3D filter. Motion uses `testsrc2`; distinct uses `testsrc` with `eq=contrast=0.72:brightness=-0.04:enable='between(t,12,47)',noise=alls=4:allf=t+u:all_seed=58391,setsar=1`. H.264 ultrafast CRF20, GOP120, 2 threads. A separate 30s motion screen uses Tune1 / QPC2; do not mix its reference or full-file result with the 60s tests. FFmpeg 8.1.3 / SVT-AV1 4.3.0, two-CPU affinity, actual low-memory governor LP1/FT1. Exact reference x265 fast CRF26 LA14 pools2 frame-threads1, 720p cap/denoise, video-only yuv420p10le. Samples are entirely synthetic and local. All decoded timestamp sequences match; no production or report-family extension.

| Fixture | Recipe | x265 s | AV1 s | x265 B | AV1 B | Peak process KiB x265 / AV1 | Size Δ | Speed gain | Weak | Gates failed |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---|
| motion 60s | P9-Q38-T4-QPC0 | 33.382 | 27.366 | 3,014,427 | 3,913,578 | 205,804 / 139,488 | +29.83% | +18.02% | 210 | size, weak |
| motion 60s | P8-Q38.25-T4-QPC0 | 33.382 | 34.957 | 3,014,427 | 3,291,548 | 205,804 / 158,336 | +9.19% | -4.72% | 133 | size, speed, weak |
| motion 60s | P8-Q41-T4-QPC0 | 33.382 | 33.460 | 3,014,427 | 2,599,094 | 205,804 / 159,892 | -13.78% | -0.23% | 182 | speed, weak, Cr |
| distinct 60s | P9-Q38-T4-QPC0 | 23.349 | 14.471 | 382,799 | 480,550 | 204,168 / 138,644 | +25.54% | +38.02% | 0 | size |
| distinct 60s | P8-Q38.25-T4-QPC0 | 23.349 | 18.010 | 382,799 | 432,302 | 204,168 / 163,072 | +12.93% | +22.87% | 0 | size |
| distinct 60s | P8-Q41-T4-QPC0 | 23.349 | 17.834 | 382,799 | 388,781 | 204,168 / 162,604 | +1.56% | +23.62% | 0 | size |
| motion 30s | P8-Q36-T1-QPC2 | 16.150 | 12.852 | 1,504,094 | 1,508,450 | 206,644 / 158,728 | +0.29% | +20.42% | 30 | size, weak, Ssim, Cb, Cr |
| motion 30s | P8-Q38-T1-QPC2 | 16.150 | 12.698 | 1,504,094 | 1,146,410 | 206,644 / 157,556 | -23.78% | +21.37% | 74 | weak, Vmaf, Ssim, Cb, Cr |
| motion 30s | P7-Q35-T1-QPC2 | 16.150 | 15.496 | 1,504,094 | 1,445,406 | 206,644 / 160,588 | -3.90% | +4.05% | 3 | weak, Ssim |
| motion 30s | P9-Q36-T1-QPC2 | 16.150 | 10.110 | 1,504,094 | 1,685,918 | 206,644 / 139,060 | +12.09% | +37.40% | 68 | size, weak, Vmaf, Ssim, Cb |

Worst one-second average candidate-minus-reference full metrics; negative values and any weak frames are strict rejects.

| Fixture | Recipe | VMAF | SSIM | PSNR Y | PSNR Cb | PSNR Cr |
|---|---|---:|---:|---:|---:|---:|
| motion 60s | P9-Q38-T4-QPC0 | +0.387953 | +0.000529 | +0.916897 | +0.756588 | +0.496235 |
| motion 60s | P8-Q38.25-T4-QPC0 | +0.551378 | +0.000598 | +0.896371 | +0.958938 | +0.593380 |
| motion 60s | P8-Q41-T4-QPC0 | +0.144091 | +0.000318 | +0.436373 | +0.315163 | -0.322038 |
| distinct 60s | P9-Q38-T4-QPC0 | +0.193794 | +0.000279 | +4.024118 | +3.623408 | +3.652356 |
| distinct 60s | P8-Q38.25-T4-QPC0 | +0.343597 | +0.000316 | +4.604310 | +4.438994 | +4.477557 |
| distinct 60s | P8-Q41-T4-QPC0 | +0.135894 | +0.000274 | +4.149129 | +3.873373 | +3.857842 |
| motion 30s | P8-Q36-T1-QPC2 | +0.518682 | -0.000496 | +0.783229 | -0.267811 | -0.029683 |
| motion 30s | P8-Q38-T1-QPC2 | -0.116761 | -0.001029 | +0.076863 | -0.798840 | -0.820960 |
| motion 30s | P7-Q35-T1-QPC2 | +1.131160 | -0.000074 | +1.171800 | +0.578039 | +0.568129 |
| motion 30s | P9-Q36-T1-QPC2 | -0.102811 | -0.000778 | +0.521149 | -0.210855 | +0.097274 |

## Conclusion

All six full-60s candidates and the four 30s motion screens reject. Q41 on the distinct source is close on size (+1.56%) and otherwise passes full local fidelity/speed on that fixture; Q41 on motion is smaller but slower and produces weak frames and chroma-window losses. This demonstrates why the 1080×1920 P8/Q41 size retry cannot be generalized based on identical 406×720 output geometry. Tune1 P7/Q35 is close on motion but not qualified: 3 weak frames and 2 negative SSIM windows. Further bounded sweeps may identify distinct source-specific candidates; until then, no admission or preset change.

Follow-up: [higher-CRF convergence on the distinct source and further motion screens](av1-portrait720-distinct-crf.md). Results remain source-specific.
