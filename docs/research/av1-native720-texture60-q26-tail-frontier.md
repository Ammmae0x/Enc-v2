# Q26 high-texture AV1 size/fidelity frontier and weak-frame controls

**Scope:** independent offline native 720p60 H.264 8-bit BT.709 synthetic cellular texture, exact 16-second source. This is not a full video or Railway benchmark. The source is shorter than the existing 45-second report-only grain trial scope. No active codec, preset or gate changes.

![Measured weak-frame and size outcomes](av1-texture60-q26-tail-frontier.svg)

![Matched decoded representative crops](av1-texture60-q26-tail-crops.png)

## Measured frontier

| Window / candidate | x265 bytes | AV1 bytes | Δ size | Original VMAF V0/V1 Δ | Original weak V0/V1 | Total weak / negative metric observations | Worst FR CAMBI Δ | Local encode s | Local peak KiB | Outcome |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|
| 7s / P4-Q39-T0-QPC3-TF0-H2-G4 | 6,108,832 | 6,468,501 | +5.888% | +10.263/+9.249 | 0/0 | 0/0 | +0.000000 | 92.180 | 244,148 | Reject size |
| 7s / P4-Q40.5-T0-QPC3-TF0-H2-G4 | 6,108,832 | 5,726,930 | -6.252% | +8.969/+7.501 | 0/0 | 0/0 | +0.000000 | 99.930 | 243,768 | Strict sampled pass |
| 7s / P4-Q41-T0-QPC3-TF0-H2-G4 | 6,108,832 | 5,537,139 | -9.358% | +8.532/+6.878 | 0/0 | 0/0 | +0.000000 | 101.173 | 242,976 | Strict sampled pass |
| 1s / P4-Q41-T0-QPC3-TF0-H2-G4 | 11,364,600 | 11,320,487 | -0.388% | +10.117/+7.519 | 0/3 | 5/0 | +0.000000 | 111.376 | 237,016 | Reject fidelity |
| 11s / P4-Q41-T0-QPC3-TF0-H2-G4 | 4,572,290 | 4,237,826 | -7.315% | +7.478/+5.601 | 0/1 | 2/0 | +0.000000 | 87.994 | 236,144 | Reject fidelity |
| 1s / P4-Q40.75-T1-QPC3-TF0-H2-G4 | 11,364,600 | 11,350,907 | -0.120% | +11.056/+7.210 | 0/2 | 3/12 | +0.000000 | 108.875 | 238,844 | Reject fidelity |
| 1s / P3-Q41-T0-QPC3-TF0-H2-G4 | 11,364,600 | 10,466,136 | -7.906% | +10.330/+7.426 | 0/0 | 0/0 | +0.000000 | 158.282 | 233,168 | Reject local >120s |
| 1s / P4-Q41-T0-QPC3-TF0-H3-G4 | 11,364,600 | 11,403,672 | +0.344% | +9.701/+7.432 | 0/0 | 0/0 | +0.000000 | 101.843 | 290,448 | Reject size |
| 1s / P4-Q41-T0-QPC1-TF0-H2-G4 | 11,364,600 | 11,975,711 | +5.377% | +12.026/+9.542 | 0/0 | 0/0 | +0.000000 | 127.167 | 231,908 | Reject size, local >120s |
| 1s / P4-Q41.25-T0-QPC3-TF0-H3-G4 | 11,364,600 | 11,258,906 | -0.930% | +9.281/+7.026 | 0/2 | 4/0 | +0.000000 | 101.363 | 290,704 | Reject fidelity |
| 1s / P4-Q41.5-T0-QPC3-TF0-H3-G4 | 11,364,600 | 11,045,940 | -2.804% | +9.320/+6.987 | 0/2 | 4/0 | +0.000000 | 99.111 | 291,488 | Reject fidelity |
| 7s / P3-Q41-T0-QPC3-TF0-H2-G4 | 6,108,832 | 3,865,887 | -36.716% | +9.173/+6.722 | 0/0 | 0/0 | +0.000000 | 144.489 | 242,744 | Reject local >120s |
| 11s / P3-Q41-T0-QPC3-TF0-H2-G4 | 4,572,290 | 3,071,175 | -32.831% | +7.976/+5.236 | 0/3 | 6/0 | +0.000000 | 131.646 | 235,452 | Reject fidelity, local >120s |
| 1s / P4-Q41-T0-QPC3-TF0-H3-G2 | 11,364,600 | 11,403,672 | +0.344% | +9.702/+7.368 | 0/0 | 0/0 | +0.000000 | 100.454 | 290,848 | Reject size |
| 1s / P4-Q41-T0-QPC3-TF0-H3-G0 | 11,364,600 | 11,380,273 | +0.138% | +9.702/+7.368 | 0/0 | 0/0 | +0.000000 | 75.720 | 293,276 | Reject size |

The P3/Q41 candidate reached strict quality/size at 1s and 7s, including a 36.716% middle-window size reduction, but the 11s window still had three weak VMAF V1 frames in each reference (115, 215, 235). All three local encode times exceeded the current 120-second candidate bound (158.282, 144.489 and 131.646 seconds). This is a promising quality/size frontier, not an accepted common candidate.

The earlier Q39 grain recipe exceeded the x265 size budget in the middle window. Q40.5 and Q41 brought the size below the matched reference with no local fidelity or banding regressions in that window. However, the fixed Q41 recipe failed both outer windows. At 1s the original newer-model weak frames were 105, 135, and 185 (−2.511234, −2.216419 and −2.195470 points); at 11s frame 165 lost −2.915654. Old VMAF and every one-second mean could still pass despite these isolated newer-model failures. Each loss remains a reject, not a rounded pass.

## Reproduction and limits

- Exact source signature 960 packets / 0594093ab68a9d588beae00b4316d0c8fb1856743d8510e91876bd1640eda8f0. Same x265 fast Q26 / lookahead14 / filter threads2 / pools2 recipe observed on Railway.
- FFmpeg 8.1.3 and SVT-AV1 4.3 with local two-core test. Exact source/decoded stage identity, chroma, colour and PTS. Video-only size; actual runtime scout remains report-only.
- Both VMAF models, original and filtered references, float SSIM, Y/Cb/Cr PSNR for every one-second block, and full-reference CAMBI on original. Counts across reference/model combinations are observations, not unique frames.
- Local timing and process peaks do not measure Railway total memory; Q26 native720p60 report uses an existing 120s per-candidate limit. A slower result can be useful research but not qualification of the currently bounded path.

[Exact machine-readable results and sanitized commands](av1-texture60-q26-tail-evidence.json).

## Temporal hierarchy and grain control

At the difficult 1s window, H3 at P4/Q41/T0 removed every measured weak frame and local/banding regression that the H2 candidate exposed. Grain 4 and grain 2 produced exactly the same 11,403,672-byte output size (0.344% oversized). Grain disabled reduced that to 11,380,273 bytes, only 0.138% above x265, with all fidelity gates passing and a measured 75.720s local encode. Both increased the local process peak versus H2, and neither passed the exact size condition. H3/Q41.25 and Q41.5 with grain 4 crossed the size boundary but each introduced four weak metric observations. No thresholds were rounded, no encoding option was activated, and no trial was promoted into the current bounded report.
