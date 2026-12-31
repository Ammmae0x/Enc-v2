# Native HEVC8 480p24 motion: P5 motion quality-first full-source AV1 frontier

![Measured full-source candidate comparisons](av1-native480p24-hevc8-motion-quality-first-p5-frontier.svg)

**Research only.** Regenerated 60s neutral high-motion holdout recipe; this is a paired parameter follow-up, not a third independent holdout. The source is 854×480p24, HEVC 8-bit, video-only. Exact 1,440 normalized decoded PTS and output geometry. 3/6 strict candidate/reference comparisons pass. P5/Q32.5 and Q33 had zero local fidelity losses but increased bytes by 14.22% and 8.20% versus Q26; this sweep increases CRF while holding quality preset and all gates constant; a source-specific pass is not evidence for other footage, production activation or an end-to-end Railway memory claim.

## x265-Q26

39.689s, 6,060,248 B, peak 224,048 KiB.

| Candidate | Seconds | Bytes | Peak KiB | Speed Δ | Size Δ | Weak | Worst 1s VMAF Δ | Neg. windows V/S/Y/Cb/Cr | Gate |
|---|---:|---:|---:|---:|---:|---:|---:|---|---|
| P5-Q34.5-T1-QPC3-bounded | 61.901 | 5,628,676 | 183,076 | -55.97% | -7.12% | 0 | +0.9653 | 0/0/0/0/0 | PASS |
| P5-Q35.5-T1-QPC3-bounded | 55.892 | 4,992,908 | 182,660 | -40.82% | -17.61% | 0 | +0.7924 | 0/0/0/0/0 | PASS |
| P5-Q36.5-T1-QPC3-bounded | 55.080 | 4,459,778 | 183,072 | -38.78% | -26.41% | 0 | +0.4576 | 0/3/0/0/15 | REJECT |

## x265-Q28

37.279s, 4,660,065 B, peak 216,644 KiB.

| Candidate | Seconds | Bytes | Peak KiB | Speed Δ | Size Δ | Weak | Worst 1s VMAF Δ | Neg. windows V/S/Y/Cb/Cr | Gate |
|---|---:|---:|---:|---:|---:|---:|---:|---|---|
| P5-Q34.5-T1-QPC3-bounded | 61.901 | 5,628,676 | 183,076 | -66.05% | +20.79% | 0 | +2.4013 | 0/0/0/0/0 | REJECT |
| P5-Q35.5-T1-QPC3-bounded | 55.892 | 4,992,908 | 182,660 | -49.93% | +7.14% | 0 | +2.1090 | 0/0/0/0/0 | REJECT |
| P5-Q36.5-T1-QPC3-bounded | 55.080 | 4,459,778 | 183,072 | -47.75% | -4.30% | 0 | +1.8403 | 0/0/0/0/0 | PASS |

## Quality/compression decision

| Candidate | Mean VMAF Δ vs Q26 | Mean SSIM Δ | PSNR Y/Cb/Cr Δ (dB) | FFmpeg peak RSS Δ |
|---|---:|---:|---|---:|
| P5-Q34.5-T1-QPC3-bounded | +1.4756 | +0.001470 | +1.566/+1.197/+1.283 | -18.29% |
| P5-Q35.5-T1-QPC3-bounded | +1.1920 | +0.000939 | +1.191/+0.778/+0.754 | -18.47% |
| P5-Q36.5-T1-QPC3-bounded | +0.8627 | +0.000488 | +0.874/+0.398/+0.242 | -18.29% |

P5/Q34.5 offers the wider quality margin vs Q26, while Q35.5 compresses more (−17.61%, minimum VMAF delta +0.792 and every other one-second metric nonnegative). Q36.5 is smaller still but fails Q26 with 3 negative SSIM and 15 negative Cr-PSNR windows; the positive worst VMAF does not rescue this. Q36.5 passes the separately measured CRF28 target. Independent source holdout required before extending any report-only proposal.

## Reproduction

Pinned FFmpeg8.1.3, two lab cores. Source `testsrc2=s=854x480:r=24:d=60`, contrast .88 brightness −.01 enabled seconds 15–48, 24px grid white at 8%, noise alls2 seed91873, square pixels, exact tv/left progressive SDR tags and integer24 clocks, libx265 ultrafast CRF20 pools2/frame-threads1/rc-lookahead8 GOP96 yuv420p. Actual x265 fast CRF26 LA14 FT2 and CRF28 LA12 FT1, two threads, 720p cap Lanczos and hqdn3d=1.2:1.2:4:4. Both references use pools2/frame-threads1 aq-mode2:no-sao1:deblock=-1,-1:strong-intra-smoothing0, GOP96 yuv420p10le. Each AV1 candidate is from actual bounded governor argv captured in raw rows. Compute libvmaf every frame, float SSIM and PSNR Y/Cb/Cr against the same filtered input, exact geometry/PTS. Quality-size gate requires no larger file, zero frame VMAF loss over 2, all five metrics nonnegative in every one-second window.

No runtime change. The Dec31 quality-first requirement treats speed as a reported tradeoff, not a mandatory research pass. P5/Q33 achieved all local quality metrics on the independent high-motion source but was 8.20% larger than Q26; higher CRF is investigated for compression without local fidelity loss. Investigate source-specific winners on distinct independently generated sources and real preview overhead; retain x265 fallback.

[Five measured rows](av1-native480p24-hevc8-motion-quality-first-p5-frontier.jsonl).
