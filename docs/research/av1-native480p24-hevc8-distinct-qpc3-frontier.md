# Native HEVC8 480p24 distinct: QPC3 fine full-source AV1 frontier

![Measured full-source candidate comparisons](av1-native480p24-hevc8-distinct-qpc3-frontier.svg)

**Research only.** Reused 60 s neutral full distinct source from the earlier QPC2 experiment; this is a paired parameter follow-up, not an independent holdout. The source is 854×480p24, HEVC 8-bit, video-only. Exact 1,440 normalized decoded PTS and output geometry. 0/8 strict candidate/reference comparisons pass. This sweep targets QPC3 after QPC2 nearly matched CRF26 bytes; a source-specific pass is not evidence for other footage, production activation or an end-to-end Railway memory claim.

## x265-Q26

23.492s, 448,675 B, peak 226,372 KiB.

| Candidate | Seconds | Bytes | Peak KiB | Faster | Size Δ | Weak | Worst 1s VMAF Δ | Neg. windows V/S/Y/Cb/Cr | Gate |
|---|---:|---:|---:|---:|---:|---:|---:|---|---|
| P7-Q32-T1-QPC3-bounded | 17.832 | 431,235 | 179,584 | +24.09% | -3.89% | 0 | -0.0439 | 2/0/0/0/0 | REJECT |
| P7-Q32.5-T1-QPC3-bounded | 18.378 | 420,336 | 180,108 | +21.77% | -6.32% | 0 | -0.1355 | 3/0/0/0/0 | REJECT |
| P7-Q33-T1-QPC3-bounded | 17.823 | 410,970 | 180,424 | +24.13% | -8.40% | 0 | -0.0608 | 3/0/0/0/0 | REJECT |
| P8-Q33-T1-QPC3-bounded | 13.808 | 431,405 | 172,732 | +41.22% | -3.85% | 0 | -0.1606 | 2/0/0/0/0 | REJECT |

## x265-Q28

23.356s, 393,747 B, peak 216,852 KiB.

| Candidate | Seconds | Bytes | Peak KiB | Faster | Size Δ | Weak | Worst 1s VMAF Δ | Neg. windows V/S/Y/Cb/Cr | Gate |
|---|---:|---:|---:|---:|---:|---:|---:|---|---|
| P7-Q32-T1-QPC3-bounded | 17.832 | 431,235 | 179,584 | +23.65% | +9.52% | 0 | +0.2635 | 0/0/0/0/0 | REJECT |
| P7-Q32.5-T1-QPC3-bounded | 18.378 | 420,336 | 180,108 | +21.31% | +6.75% | 0 | +0.2611 | 0/0/0/0/0 | REJECT |
| P7-Q33-T1-QPC3-bounded | 17.823 | 410,970 | 180,424 | +23.69% | +4.37% | 0 | +0.2605 | 0/0/0/0/0 | REJECT |
| P8-Q33-T1-QPC3-bounded | 13.808 | 431,405 | 172,732 | +40.88% | +9.56% | 0 | +0.1522 | 0/0/0/0/0 | REJECT |

## Reproduction

Pinned FFmpeg8.1.3, two lab cores. Source `testsrc=s=854x480:r=24:d=60` with horizontal flip, contrast .85 and brightness −.018 enabled seconds 11–49, noise alls3 seed71487, square pixels, libx265 ultrafast CRF20 pools2/frame-threads1/rc-lookahead8 GOP96 yuv420p. Actual x265 fast CRF26 LA14 FT2 and CRF28 LA12 FT1, two threads, 720p cap Lanczos and hqdn3d=1.2:1.2:4:4. Both references use pools2/frame-threads1 aq-mode2:no-sao1:deblock=-1,-1:strong-intra-smoothing0, GOP96 yuv420p10le. Each AV1 candidate is from actual bounded governor argv captured in raw rows. Compute libvmaf every frame, float SSIM and PSNR Y/Cb/Cr against the same filtered input, exact geometry/PTS. Strict requires no larger file, faster wall time, zero frame VMAF loss over 2, all five metrics nonnegative in every one-second window.

No runtime change. The previous near-miss was P7/Q32.5/T1/QPC2: +0.38% bytes and one negative VMAF window against CRF26. Investigate source-specific winners on distinct independently generated sources and real preview overhead; retain x265 fallback.

[Six measured rows](av1-native480p24-hevc8-distinct-qpc3-frontier.jsonl).
