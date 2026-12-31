# Native HEVC8 480p24 distinct: full 60-second dual-reference AV1 frontier

![Measured full-source candidate comparisons](av1-native480p24-hevc8-distinct-dual-frontier.svg)

**Research only.** One independent 60 s neutral full distinct source at 854×480p24, HEVC 8-bit, video-only. Exact 1,440 normalized decoded PTS and output geometry. 0/8 strict candidate/reference comparisons pass. A source-specific pass is not evidence for other footage, production activation or an end-to-end Railway memory claim.

## x265-Q26

23.589s, 448,675 B, peak 226,648 KiB.

| Candidate | Seconds | Bytes | Peak KiB | Faster | Size Δ | Weak | Neg. windows V/S/Y/Cb/Cr | Gate |
|---|---:|---:|---:|---:|---:|---:|---|---|
| P9-Q42-T4-QPCNone-bounded | 11.688 | 662,031 | 152,064 | +50.45% | +47.55% | 0 | 3/0/0/0/0 | REJECT |
| P7-Q32.5-T1-QPC2-bounded | 17.360 | 450,400 | 180,076 | +26.41% | +0.38% | 0 | 1/0/0/0/0 | REJECT |
| P7-Q31.5-T1-QPC2-bounded | 17.280 | 472,267 | 180,424 | +26.75% | +5.26% | 0 | 0/0/0/0/0 | REJECT |
| P8-Q33-T1-QPC2-bounded | 13.771 | 460,370 | 173,796 | +41.62% | +2.61% | 0 | 2/0/0/0/0 | REJECT |

## x265-Q28

23.148s, 393,747 B, peak 215,392 KiB.

| Candidate | Seconds | Bytes | Peak KiB | Faster | Size Δ | Weak | Neg. windows V/S/Y/Cb/Cr | Gate |
|---|---:|---:|---:|---:|---:|---:|---|---|
| P9-Q42-T4-QPCNone-bounded | 11.688 | 662,031 | 152,064 | +49.51% | +68.14% | 0 | 0/0/0/0/0 | REJECT |
| P7-Q32.5-T1-QPC2-bounded | 17.360 | 450,400 | 180,076 | +25.00% | +14.39% | 0 | 0/0/0/0/0 | REJECT |
| P7-Q31.5-T1-QPC2-bounded | 17.280 | 472,267 | 180,424 | +25.35% | +19.94% | 0 | 0/0/0/0/0 | REJECT |
| P8-Q33-T1-QPC2-bounded | 13.771 | 460,370 | 173,796 | +40.51% | +16.92% | 0 | 0/0/0/0/0 | REJECT |

## Reproduction

Pinned FFmpeg8.1.3, two lab cores. Source `testsrc=s=854x480:r=24:d=60` with horizontal flip, contrast .85 and brightness −.018 enabled seconds 11–49, noise alls3 seed71487, square pixels, libx265 ultrafast CRF20 pools2/frame-threads1/rc-lookahead8 GOP96 yuv420p. Actual x265 fast CRF26 LA14 FT2 and CRF28 LA12 FT1, two threads, 720p cap Lanczos and hqdn3d=1.2:1.2:4:4. Both references use pools2/frame-threads1 aq-mode2:no-sao1:deblock=-1,-1:strong-intra-smoothing0, GOP96 yuv420p10le. Each AV1 candidate is from actual bounded governor argv captured in raw rows. Compute libvmaf every frame, float SSIM and PSNR Y/Cb/Cr against the same filtered input, exact geometry/PTS. Strict requires no larger file, faster wall time, zero frame VMAF loss over 2, all five metrics nonnegative in every one-second window.

No runtime change. Investigate source-specific winners on distinct independently generated sources and real preview overhead; retain x265 fallback.

[Six measured rows](av1-native480p24-hevc8-distinct-dual-frontier.jsonl).
