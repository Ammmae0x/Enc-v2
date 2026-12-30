# Native 480p24 HEVC10: a measured P7 trial proposal

![Three measured native 480p24 clips; two pass, third rejects](../images/av1-native480p24-p7-governed.svg)

## What changed in the research

The previous P9 family often failed local metric or size checks. Slower algorithmic preset P7 with Tune 1 / QPC 2 improved compression and local fidelity without sacrificing the requested speed advantage. The first positive single-clip candidate P7/Q34 passed the 24-second test (28.21% time reduction, 23.51% smaller) but **failed** the distinct mixed-motion 60-second holdout (one weak VMAF frame, lower local SSIM and Cr PSNR). P7/Q33 passed mixed motion but failed one VMAF window on the 24-second clip; Q33.5 had one weak frame on that clip. Therefore an apparently close mean score is not sufficient.

Retest P7/Q32.0 and Q32.5 under the actual low-memory command rewriting logic (one filter thread; LP1, LA8, H4; Tune1 and QPC2 retained; two decoder/output threads). The x265 comparator uses the observed live-effective CRF26, fast, pools2/frame1/LA14, AQ2/no-SAO/deblock−1/−1/strong-intra-smoothing=0. Both paths use the same 720p-ceiling Lanczos and hqdn3d filter chain, 10-bit output, GOP96, no audio. Encodes ran sequentially on two pinned CPU cores with pinned FFmpeg 8.1/SVT4.3 and allocator bounds. RSS is process peak, not total Railway memory.

A is graded-contrast/noise slow-motion (24s) resized from the neutral 720p HEVC10 source. B is a different 60s sequence composed of 0–12s and 28–60s slow motion from that same base, plus a separately generated 16s full-cadence motion segment. **A and B are not statistically independent** because they share some source content. C is an independent low-motion `testsrc` clip, 60s, with a distinct pattern. All are generated neutral fixtures, not user footage. Each is re-encoded to exact native 854×480 HEVC10, 24 fps, square pixels. No production input was used.

## Selected proposal P7 / 32.5 / T1 / QPC2

| Fixture | Encode wall time Δ | Video file bytes Δ | Peak RSS MiB | Frames losing >2 VMAF | Strict gate |
|---|---:|---:|---:|---:|---|
| A — slow-motion 24s | 13.898→10.705 (-22.97%) | 1,400,488→1,216,163 (-13.16%) | 226.0→181.3 | 0/576 | PASS |
| B — mixed-motion 60s | 34.345→27.955 (-18.61%) | 3,467,706→3,172,821 (-8.50%) | 227.6→181.1 | 0/1440 | PASS |
| C — distinct low-motion 60s | 26.120→19.940 (-23.66%) | 513,820→514,398 (+0.11%) | 225.0→180.8 | 1/1440 | REJECT |

Worst one-second window delta, evaluated from all aligned frames against the identical filtered source (positive is better):

| Fixture | VMAF | SSIM | PSNR Y (dB) | PSNR Cb (dB) | PSNR Cr (dB) |
|---|---:|---:|---:|---:|---:|
| A — slow-motion 24s | +0.31074 | +0.0003025 | +1.04519 | +0.73777 | +0.57924 |
| B — mixed-motion 60s | +0.64722 | +0.0001277 | +0.48562 | +0.53098 | +0.38426 |
| C — distinct low-motion 60s | -0.66262 | -0.0010976 | +1.44135 | +2.38846 | +2.49172 |

Q32.0 also passed A and B (time −22.72%/−18.79%; size −9.03%/−4.13%). Q32.5 saved more size with both gates still passing. C demonstrates that the stronger proposal **must not** become a general default: output is 0.11% larger, 19/60 VMAF windows and 13/60 SSIM windows regress, and one frame loses more than two VMAF points.

The implementation only selects the measured P7 recipe for the **report-only adaptive preview** of exact 854×480 HEVC10 progressive square-pixel integer 24 fps sources, not H264, fractional cadence, unverified SAR/field order, other sizes, or general production encoding. All sample alignment, source identity, memory admission, local PSNR, speed, size and full-quality rules still apply. No setting, deployment, or active encoding default is changed. Even a positive sample is not proof of full-video fidelity.

## Actual report-path integration

Executed the actual preview module on the real generated B60 file, using the extracted actual low-memory command rewriter and simulated available headroom (not Railway). The ordered 30s direct window produced 224,706 → 203,343 bytes (−9.5%), local encode wall 2.536 → 1.913s, 96 matched decoded PTS, zero weak VMAF frames and positive full local quality (+0.8372 VMAF, +0.000434 SSIM, +1.48/+1.32/+1.13 dB PSNR). The full report still correctly rejected the candidate on the 60s input because conservative projected net saving after the 11.2s probe was −1.8s. This is a useful independent safeguard; a long video may amortize the probe, but no live admission is implied.

Reproduction: generated neutral source with libx265 ultrafast CRF18, two threads, x265 pools2/frame-threads1/rc-lookahead8 and GOP96, Lanczos resizing/setsar=1; use the exact reference above and AV1 nested `crf=32.5:lp=1:lookahead=8:hierarchical-levels=4:tune=1:qp-scale-compress-strength=2` plus preset 7. Apply `build_low_memory_command` to the AV1 argv to preserve the actual optional probe governor. Validate decoded normalized PTS; run libvmaf for every frame with `feature='name=psnr|name=float_ssim'`, and compare aligned consecutive 24-frame windows.
