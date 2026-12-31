# Independent native 720p60 AV1 late-window banding stress test

**Scope:** report-only, neutral generated fractal source. No default, runtime or memory-policy changes. These are four-second windows, not a full video or Railway measurement.

![Measured late-window quality gates](av1-fractal-banding-refinement.svg)

![Representative decoded crop](av1-fractal-banding-decoded-crops.png)

The prior bounded first-filtered-quality retry (#1141) correctly rejected a later original-reference banding regression on an independent source. First window at 7s: 980,625 vs 1,012,556 B, all gates passed. Second window at 40s: 1,265,976 vs 1,309,425 B, all five local fidelity metrics and both VMAF models passed, yet FR CAMBI worst second increased by 0.162578 (local seconds 2 and 3). Third window was not evaluated. Actual preview stopped in 209.132s within 420s, and did not use the first-quality retry.

## Exact late-window refinement

| Candidate | Bytes | Δ size | Original VMAF V0 / V1 | FR CAMBI mean / worst second Δ | Weak / negative local windows¹ | Encode s | Local peak KiB | Result |
|---|---:|---:|---:|---:|---:|---:|---:|---|
| P4 Q41 (actual preview) | 1,265,976 | -3.318% | +4.220 / +2.818 | +0.041183 / +0.162578 | 0 / 0 | 33.664 | — | Reject |
| P4-Q40.5-T1-QPC3-TF0-H2 | 1,314,338 | +0.375% | +4.456 / +2.995 | +0.034026 / +0.134004 | 0 / 0 | 32.842 | 222948 | Reject |
| P3-Q40.5-T1-QPC3-TF0-H2 | 1,294,760 | -1.120% | +5.058 / +3.304 | +0.012463 / +0.049851 | 0 / 0 | 71.261 | 225852 | Reject |
| P3-Q41-T1-QPC3-TF0-H2-G2 | 1,274,069 | -2.700% | +4.817 / +3.117 | +0.015042 / +0.055460 | 0 / 0 | 102.989 | 225140 | Reject |
| P3-Q41-T1-QPC3-TF0-H2-G4 | 1,274,165 | -2.693% | +4.814 / +3.122 | +0.000000 / +0.000000 | 0 / 0 | 100.478 | 225228 | Strict sampled pass |

¹ Counts sum across measured references and models for independent refinement, not unique frame counts; the actual P4/Q41 control-flow row uses the original-reference report. No rounding is used for pass/fail.

## Reproducibility

- FFmpeg 8.1.3, SVT-AV1 4.3; 2-core lab; 1280×720 60 fps limited BT.709 H.264 8-bit source, 48s / 2880 packets. Source packet signature 53fa7bf85f87834a9e91bb3d1be7b9fb9d5c4a1042b9bb7d222e199a81a1b2df.
- Late stage exact decoded source-frame SHA-256 witness 03e7fccff684ea2d1c1369ccd18a023639c4264dec997087f5d4edc45504ea74; 240 frames. The reference is the same measured x265 Q28/LA12/FT1, not a claim that current production always uses Q28.
- Compare against filtered and untouched stage references using VMAF v0.6.1 and v1.0.16_3d0h, float SSIM, Y/Cb/Cr PSNR per second, and full-reference CAMBI (original/V0). Size is video-only.
- Exact normalized PTS, source/output colour checks, stream geometry and local weak-frame/per-second gates retained. Process peak RSS is local and not total Railway RAM.
- Grain tested with denoise disabled; it is not blindly enabled. Any size or banding regression remains rejected.
## Interpretation

Lowering CRF by half a point at P4 exceeded the size budget and did not eliminate banding. A slower P3 Q40.5 improved all local fidelity measurements, and reduced the worst banding delta by roughly 69%, but was still correctly rejected. Adding grain strength 2 to P3 Q41 also left a positive banding delta. Grain strength 4 (denoise disabled) was the only measured late-window candidate with a zero full-reference CAMBI mean and worst-second increase, zero weak/local-negative fidelity observations, and a smaller file (−2.693%). Original-reference VMAF rose +4.814 / +3.122. The 100.478s encode exceeds the current 90s candidate cap even on this four-second sample; it must not be promoted into the active preview path or a preset on these results. Continued independent windows and resource validation are required. No quality gate was relaxed.

## Held-out windows, same exact candidate (P3/Q41/T1/QPC3/H2/TF0/G4)

| Offset | x265 bytes | AV1 bytes | Δ size | Original VMAF V0 / V1 Δ | Worst 1s FR CAMBI Δ | Weak / negative local windows | Encode s | Local peak KiB | Strict quality/size outcome |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|
| 7s | 1,012,556 | 984,641 | -2.757% | +5.953 / +4.384 | +0.000000 | 0 / 0 | 90.097 | 227,256 | Pass |
| 24s | 1,191,787 | 1,180,364 | -0.958% | +5.266 / +4.224 | +0.000000 | 0 / 0 | 97.757 | 225,824 | Pass |
| 40s | 1,309,425 | 1,274,165 | -2.693% | +4.814 / +3.122 | +0.000000 | 0 / 0 | 100.478 | 225,228 | Pass |

Aggregate sampled size change: -2.123%; strict sampled quality/size passes: 3/3. These are separate local 4-second windows, not a full-video guarantee or recommendation. The native preview per-candidate 90s ceiling remains unchanged, so any slower sample cannot be promoted to the currently bounded preview on this evidence. No preset or production activation.

[Exact machine-readable measurements and sanitized argv](av1-fractal-banding-evidence.json).
