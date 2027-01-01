# Do not hide a weak sampled scene behind a good average

Existing automatic quality comparison samples three nominal 5-second windows, using aligned 480×270/12fps frames. A mean SSIM can pass even though one sampled scene is clearly poorer. Arithmetic averaging PSNR in decibels also returned `inf` whenever just one sample was perfect, even when another contained real error.

![Actual decoded stills at 11 seconds: original test pattern left and deliberately blurred candidate right](assets/sample-quality-window-real-comparison.jpg)

This is a neutral **synthetic control**, not private footage, an AV1-vs-HEVC result, or a full-video quality claim. Source: FFmpeg `testsrc2`, 1280×720, 30fps, 20 seconds, lossless H.264 CRF0. Candidate: same source, only t=10–14.999s blurred via `boxblur=6:2`, losslessly encoded afterward. Both video-only. Actual repository metric function and parser executed on two pinned local cores with its existing comparison graph.

![Actual measured SSIM and PSNR before and after the reporting correction](assets/sample-quality-window-results.svg)

| Unique comparison window | SSIM | FFmpeg PSNR |
|---|---:|---:|
| 3–8s | 1.000000 | ∞ |
| 10–15s | **0.889343** | 27.200119 dB |
| 15–20s | 1.000000 | ∞ |
| Equal-weight nominal windows | **0.963114** | old: ∞ → new: **31.971 dB** |

At the current 0.93 demonstration threshold, the average passed but 1 of 3 distinct sampled windows was below it. The new summary reports the worst distinct window and count, without claiming the rest of the video passed. The identical-source control remained SSIM 1 and PSNR ∞ for all three windows.

MSE-equivalent PSNR is calculated from equal-weight nominal sample errors, not arithmetic dB: `-10 log10(mean(10^(-PSNR_i/10)))`, where a perfect sample contributes zero error. The implementation uses the lowest finite dB as a stable numerical reference. Existing duplicated/clamped nominal-window weighting remains intact. Only all-perfect sampled windows return ∞. This is not a full-file pooled metric.

No extra comparison invocations: the old three windows were already measured; use their bounded evidence. A distinct local warning may appear even when mean SSIM passes. Retry triggers, thresholds, encoder preset, resource policy and deployment are unchanged. Retained-quality evidence is recomputed after accepted retries and cleared when output bytes are replaced.

[Machine-readable before/after actual measurements](sample-quality-window-evidence.json). Timing is local per computation and not Railway throughput.
