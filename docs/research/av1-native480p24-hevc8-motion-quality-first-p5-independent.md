# Native HEVC8 480p24 motion: P5 pan-motion independent quality-first full-source AV1 frontier

![Measured full-source candidate comparisons](av1-native480p24-hevc8-motion-quality-first-p5-independent.svg)

**Research only.** New independently generated 60s pan-motion holdout source with different geometry/panning, contrast and noise seed. The source is 854×480p24, HEVC 8-bit, video-only. Exact 1,440 normalized decoded PTS and output geometry. 1/6 strict candidate/reference comparisons pass. P5/Q34.5 and Q35.5 passed Q26 on the earlier motion source while Q36.5 passed Q28; this independently tests the same CRFs without changing quality/size requirements; a source-specific pass is not evidence for other footage, production activation or an end-to-end Railway memory claim.

## x265-Q26

46.513s, 8,189,522 B, peak 228,788 KiB.

| Candidate | Seconds | Bytes | Peak KiB | Speed Δ | Size Δ | Weak | Worst 1s VMAF Δ | Neg. windows V/S/Y/Cb/Cr | Gate |
|---|---:|---:|---:|---:|---:|---:|---:|---|---|
| P5-Q34.5-T1-QPC3-bounded | 63.697 | 7,293,503 | 193,728 | -36.94% | -10.94% | 2 | +0.5144 | 0/0/0/0/0 | REJECT |
| P5-Q35.5-T1-QPC3-bounded | 61.739 | 6,451,869 | 193,260 | -32.73% | -21.22% | 10 | +0.2964 | 0/1/0/4/0 | REJECT |
| P5-Q36.5-T1-QPC3-bounded | 59.414 | 5,725,730 | 192,924 | -27.74% | -30.08% | 27 | -0.1259 | 2/28/2/18/18 | REJECT |

## x265-Q28

44.060s, 6,303,304 B, peak 219,808 KiB.

| Candidate | Seconds | Bytes | Peak KiB | Speed Δ | Size Δ | Weak | Worst 1s VMAF Δ | Neg. windows V/S/Y/Cb/Cr | Gate |
|---|---:|---:|---:|---:|---:|---:|---:|---|---|
| P5-Q34.5-T1-QPC3-bounded | 63.697 | 7,293,503 | 193,728 | -44.57% | +15.71% | 0 | +1.5986 | 0/0/0/0/0 | REJECT |
| P5-Q35.5-T1-QPC3-bounded | 61.739 | 6,451,869 | 193,260 | -40.12% | +2.36% | 0 | +1.6212 | 0/0/0/0/0 | REJECT |
| P5-Q36.5-T1-QPC3-bounded | 59.414 | 5,725,730 | 192,924 | -34.85% | -9.16% | 0 | +1.1989 | 0/0/0/0/0 | PASS |

## Decision and quality detail

Q34.5 against Q26 has positive every-second metric means but two individual VMAF frames below −2; strict reject even though size is 10.94% smaller. Q35.5 and Q36.5 against Q26 have additional local quality failures. Q36.5 against the separately measured Q28 target is 9.16% smaller and passes all local quality metrics with zero weak frames, confirming a Q28-specific candidate, not a global default.

Q36.5 vs Q28 mean VMAF Δ +2.0769; mean SSIM Δ +0.001518; PSNR Y/Cb/Cr Δ +1.544/+1.118/+1.364 dB; FFmpeg peak RSS -12.23%. Actual staged samples required before any report-only alternate.

## Reproduction

Pinned FFmpeg8.1.3, two lab cores. Source `testsrc2=s=1024x576:r=24:d=60`, crop 854x480 panning x=84+78sin(t*.51), y=48+44cos(t*.73), contrast .96 brightness −.015 enabled seconds 9–46, noise alls3 seed46513, square pixels, exact tv/left progressive SDR tags and integer24 clocks, libx265 ultrafast CRF20 pools2/frame-threads1/rc-lookahead8 GOP96 yuv420p. Actual x265 fast CRF26 LA14 FT2 and CRF28 LA12 FT1, two threads, 720p cap Lanczos and hqdn3d=1.2:1.2:4:4. Both references use pools2/frame-threads1 aq-mode2:no-sao1:deblock=-1,-1:strong-intra-smoothing0, GOP96 yuv420p10le. Each AV1 candidate is from actual bounded governor argv captured in raw rows. Compute libvmaf every frame, float SSIM and PSNR Y/Cb/Cr against the same filtered input, exact geometry/PTS. Quality-size gate requires no larger file, zero frame VMAF loss over 2, all five metrics nonnegative in every one-second window.

No runtime change. The Dec31 quality-first requirement treats speed as a reported tradeoff, not a mandatory research pass. Earlier motion Q34.5/Q35.5 passed Q26 and Q36.5 passed Q28; independent pan-motion holdout tests transfer across content, not a universal claim. Investigate source-specific winners on distinct independently generated sources and real preview overhead; retain x265 fallback.

[Five measured rows](av1-native480p24-hevc8-motion-quality-first-p5-independent.jsonl).
