# Native HEVC8 480p24 distinct: QPC3 lower-CRF full-source AV1 frontier

![Measured full-source candidate comparisons](av1-native480p24-hevc8-distinct-qpc3-lower-frontier.svg)

**Research only.** Reused 60 s neutral full distinct source from the earlier QPC2 experiment; this is a paired parameter follow-up, not an independent holdout. The source is 854×480p24, HEVC 8-bit, video-only. Exact 1,440 normalized decoded PTS and output geometry. 0/6 strict candidate/reference comparisons pass. This follow-up lowers Q after P7/Q32/T1/QPC3 achieved −3.89% bytes, +24.09% speed, but two negative VMAF windows (worst −0.044); a source-specific pass is not evidence for other footage, production activation or an end-to-end Railway memory claim.

## x265-Q26

23.880s, 448,675 B, peak 226,588 KiB.

| Candidate | Seconds | Bytes | Peak KiB | Faster | Size Δ | Weak | Worst 1s VMAF Δ | Neg. windows V/S/Y/Cb/Cr | Gate |
|---|---:|---:|---:|---:|---:|---:|---:|---|---|
| P7-Q31-T1-QPC3-bounded | 17.154 | 451,944 | 180,020 | +28.17% | +0.73% | 0 | -0.1142 | 1/0/0/0/0 | REJECT |
| P7-Q31.5-T1-QPC3-bounded | 17.089 | 439,921 | 180,056 | +28.44% | -1.95% | 0 | -0.0310 | 1/0/0/0/0 | REJECT |
| P7-Q31.75-T1-QPC3-bounded | 17.988 | 436,150 | 179,992 | +24.67% | -2.79% | 0 | -0.0709 | 3/0/0/0/0 | REJECT |

## x265-Q28

23.554s, 393,747 B, peak 216,128 KiB.

| Candidate | Seconds | Bytes | Peak KiB | Faster | Size Δ | Weak | Worst 1s VMAF Δ | Neg. windows V/S/Y/Cb/Cr | Gate |
|---|---:|---:|---:|---:|---:|---:|---:|---|---|
| P7-Q31-T1-QPC3-bounded | 17.154 | 451,944 | 180,020 | +27.17% | +14.78% | 0 | +0.1932 | 0/0/0/0/0 | REJECT |
| P7-Q31.5-T1-QPC3-bounded | 17.089 | 439,921 | 180,056 | +27.45% | +11.73% | 0 | +0.2764 | 0/0/0/0/0 | REJECT |
| P7-Q31.75-T1-QPC3-bounded | 17.988 | 436,150 | 179,992 | +23.63% | +10.77% | 0 | +0.2365 | 0/0/0/0/0 | REJECT |

## Reproduction

Pinned FFmpeg8.1.3, two lab cores. Source `testsrc=s=854x480:r=24:d=60` with horizontal flip, contrast .85 and brightness −.018 enabled seconds 11–49, noise alls3 seed71487, square pixels, libx265 ultrafast CRF20 pools2/frame-threads1/rc-lookahead8 GOP96 yuv420p. Actual x265 fast CRF26 LA14 FT2 and CRF28 LA12 FT1, two threads, 720p cap Lanczos and hqdn3d=1.2:1.2:4:4. Both references use pools2/frame-threads1 aq-mode2:no-sao1:deblock=-1,-1:strong-intra-smoothing0, GOP96 yuv420p10le. Each AV1 candidate is from actual bounded governor argv captured in raw rows. Compute libvmaf every frame, float SSIM and PSNR Y/Cb/Cr against the same filtered input, exact geometry/PTS. Strict requires no larger file, faster wall time, zero frame VMAF loss over 2, all five metrics nonnegative in every one-second window.

No runtime change. The previous QPC3 sweep had 0/8 strict passes; lower Q tests seek a source-specific quality-safe point without increasing bytes. Investigate source-specific winners on distinct independently generated sources and real preview overhead; retain x265 fallback.

[Five measured rows](av1-native480p24-hevc8-distinct-qpc3-lower-frontier.jsonl).
