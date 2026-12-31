# Native HEVC8 480p24 distinct: P5/P6 quality-first full-source AV1 frontier

![Measured full-source candidate comparisons](av1-native480p24-hevc8-distinct-quality-first-frontier.svg)

**Research only.** Reused 60 s neutral full distinct source from the earlier QPC2 experiment; this is a paired parameter follow-up, not an independent holdout. The source is 854×480p24, HEVC 8-bit, video-only. Exact 1,440 normalized decoded PTS and output geometry. 4/8 strict candidate/reference comparisons pass. This sweep lowers speed preset to P5/P6 after faster QPC3 was close but had negative local windows; a source-specific pass is not evidence for other footage, production activation or an end-to-end Railway memory claim.

## x265-Q26

24.828s, 448,675 B, peak 226,244 KiB.

| Candidate | Seconds | Bytes | Peak KiB | Speed Δ | Size Δ | Weak | Worst 1s VMAF Δ | Neg. windows V/S/Y/Cb/Cr | Gate |
|---|---:|---:|---:|---:|---:|---:|---:|---|---|
| P6-Q32.5-T1-QPC3-bounded | 20.516 | 403,045 | 179,868 | +17.37% | -10.17% | 0 | -0.0863 | 1/0/0/0/0 | REJECT |
| P6-Q33-T1-QPC3-bounded | 20.441 | 393,768 | 180,184 | +17.67% | -12.24% | 0 | -0.1599 | 2/0/0/0/0 | REJECT |
| P5-Q32.5-T1-QPC3-bounded | 28.650 | 387,634 | 182,020 | -15.39% | -13.60% | 0 | +0.1039 | 0/0/0/0/0 | PASS |
| P5-Q33-T1-QPC3-bounded | 28.766 | 377,554 | 189,788 | -15.86% | -15.85% | 0 | +0.0427 | 0/0/0/0/0 | PASS |

## x265-Q28

23.292s, 393,747 B, peak 215,528 KiB.

| Candidate | Seconds | Bytes | Peak KiB | Speed Δ | Size Δ | Weak | Worst 1s VMAF Δ | Neg. windows V/S/Y/Cb/Cr | Gate |
|---|---:|---:|---:|---:|---:|---:|---:|---|---|
| P6-Q32.5-T1-QPC3-bounded | 20.516 | 403,045 | 179,868 | +11.92% | +2.36% | 0 | +0.2211 | 0/0/0/0/0 | REJECT |
| P6-Q33-T1-QPC3-bounded | 20.441 | 393,768 | 180,184 | +12.24% | +0.01% | 0 | +0.2064 | 0/0/0/0/0 | REJECT |
| P5-Q32.5-T1-QPC3-bounded | 28.650 | 387,634 | 182,020 | -23.00% | -1.55% | 0 | +0.3542 | 0/0/0/0/0 | PASS |
| P5-Q33-T1-QPC3-bounded | 28.766 | 377,554 | 189,788 | -23.50% | -4.11% | 0 | +0.3459 | 0/0/0/0/0 | PASS |

## Mean quality against the identical filtered source (effective Q26 comparison)

| Candidate | Mean VMAF Δ | Float SSIM Δ | PSNR Y/Cb/Cr Δ (dB) | Peak RSS change |
|---|---:|---:|---|---:|
| P6-Q32.5-T1-QPC3-bounded | +0.4486 | +0.000200 | +2.583/+2.209/+2.451 | -20.50% |
| P6-Q33-T1-QPC3-bounded | +0.4326 | +0.000190 | +2.455/+2.097/+2.304 | -20.36% |
| P5-Q32.5-T1-QPC3-bounded | +0.5082 | +0.000242 | +2.999/+2.641/+2.870 | -19.55% |
| P5-Q33-T1-QPC3-bounded | +0.5096 | +0.000228 | +2.846/+2.495/+2.712 | -16.11% |

P5/Q32.5 and P5/Q33 pass both fixed references on this reused source. Q32.5 retains the stronger worst-window margin against Q26; Q33 compresses more. P6/Q33 misses the Q28 size gate by exactly 21 bytes (no rounding exception). Results need independent source holdouts; quality evaluation here is vs filtered reference, and a separate scale-only end-to-end detail test is planned to include preprocessing losses.

## Reproduction

Pinned FFmpeg8.1.3, two lab cores. Source `testsrc=s=854x480:r=24:d=60` with horizontal flip, contrast .85 and brightness −.018 enabled seconds 11–49, noise alls3 seed71487, square pixels, libx265 ultrafast CRF20 pools2/frame-threads1/rc-lookahead8 GOP96 yuv420p. Actual x265 fast CRF26 LA14 FT2 and CRF28 LA12 FT1, two threads, 720p cap Lanczos and hqdn3d=1.2:1.2:4:4. Both references use pools2/frame-threads1 aq-mode2:no-sao1:deblock=-1,-1:strong-intra-smoothing0, GOP96 yuv420p10le. Each AV1 candidate is from actual bounded governor argv captured in raw rows. Compute libvmaf every frame, float SSIM and PSNR Y/Cb/Cr against the same filtered input, exact geometry/PTS. Quality-size gate requires no larger file, zero frame VMAF loss over 2, all five metrics nonnegative in every one-second window.

No runtime change. The Dec31 quality-first requirement treats speed as a reported tradeoff, not a mandatory research pass. P7/Q31.5/T1/QPC3 was 28.44% faster and 1.95% smaller against Q26 but had a negative VMAF window; P5/P6 may preserve more detail at similar size. Investigate source-specific winners on distinct independently generated sources and real preview overhead; retain x265 fallback.

[Six measured rows](av1-native480p24-hevc8-distinct-quality-first-frontier.jsonl).
