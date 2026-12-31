# Native HEVC8 720p30 motion: full 60-second dual-reference AV1 frontier

![Measured full-source candidate comparisons](av1-native720p30-hevc8-motion-dual-frontier.svg)

**Research only.** One independent 60 s neutral full motion source at 1280×720p30, HEVC 8-bit, video-only. Exact 1,800 normalized decoded PTS and output geometry. 0/8 strict candidate/reference comparisons pass. A source-specific pass is not evidence for other footage, production activation or an end-to-end Railway memory claim.

## x265-Q26

92.808s, 14,352,334 B, peak 367,276 KiB.

| Candidate | Seconds | Bytes | Peak KiB | Faster | Size Δ | Weak | Neg. windows V/S/Y/Cb/Cr | Gate |
|---|---:|---:|---:|---:|---:|---:|---|---|
| P9-Q36-T4-QPCNone-bounded | 51.122 | 16,712,515 | 258,592 | +44.92% | +16.44% | 56 | 0/0/28/1/29 | REJECT |
| P9-Q38-T4-QPCNone-bounded | 48.596 | 13,779,184 | 258,872 | +47.64% | -3.99% | 246 | 26/60/60/57/60 | REJECT |
| P8-Q34-T1-QPC2-bounded | 47.757 | 17,122,243 | 272,340 | +48.54% | +19.30% | 13 | 0/60/0/20/0 | REJECT |
| P7-Q32.5-T1-QPC2-bounded | 69.113 | 18,090,842 | 314,128 | +25.53% | +26.05% | 0 | 0/17/0/0/0 | REJECT |

## x265-Q28

89.192s, 10,930,574 B, peak 350,668 KiB.

| Candidate | Seconds | Bytes | Peak KiB | Faster | Size Δ | Weak | Neg. windows V/S/Y/Cb/Cr | Gate |
|---|---:|---:|---:|---:|---:|---:|---|---|
| P9-Q36-T4-QPCNone-bounded | 51.122 | 16,712,515 | 258,592 | +42.68% | +52.90% | 8 | 0/0/0/0/0 | REJECT |
| P9-Q38-T4-QPCNone-bounded | 48.596 | 13,779,184 | 258,872 | +45.52% | +26.06% | 59 | 0/0/0/0/12 | REJECT |
| P8-Q34-T1-QPC2-bounded | 47.757 | 17,122,243 | 272,340 | +46.46% | +56.65% | 1 | 0/0/0/0/0 | REJECT |
| P7-Q32.5-T1-QPC2-bounded | 69.113 | 18,090,842 | 314,128 | +22.51% | +65.51% | 0 | 0/0/0/0/0 | REJECT |

## Reproduction

Pinned FFmpeg8.1.3, two lab cores. Source `testsrc2=s=1280x720:r=30:d=60` with contrast .82 and brightness −.02 enabled seconds 8–51, noise alls3 seed77231, square pixels, libx265 ultrafast CRF20 pools2/frame-threads1/rc-lookahead8 GOP120 yuv420p. Actual x265 fast CRF26 LA14 FT2 and CRF28 LA12 FT1, two threads, 720p cap Lanczos and hqdn3d=1.2:1.2:4:4. Both references use pools2/frame-threads1 aq-mode2:no-sao1:deblock=-1,-1:strong-intra-smoothing0, GOP120 yuv420p10le. Each AV1 candidate is from actual bounded governor argv captured in raw rows. Compute libvmaf every frame, float SSIM and PSNR Y/Cb/Cr against the same filtered input, exact geometry/PTS. Strict requires no larger file, faster wall time, zero frame VMAF loss over 2, all five metrics nonnegative in every one-second window.

No runtime change. Investigate source-specific winners on distinct independently generated sources and real preview overhead; retain x265 fallback.

[Six measured rows](av1-native720p30-hevc8-motion-dual-frontier.jsonl).
