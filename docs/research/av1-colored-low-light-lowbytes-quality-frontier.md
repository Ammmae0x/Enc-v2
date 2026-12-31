# Colored low-light quality-first AV1 frontier

![Measured quality-size frontier](av1-colored-low-light-lowbytes-quality-frontier.svg)

![Actual aligned decoded crops](av1-colored-low-light-lowbytes-quality-frontier-crops.svg)

Two independent controlled native720p30 H.264 8-bit BT.709 low-light colored texture sources, with exact decoded stage identities and 120 aligned frames per test. Compare to observed x265 Q26/LA14 configuration. Strict dual original/filtered VMAF, local SSIM/Y/Cb/Cr and original full-reference CAMBI retained.

| Candidate | Size Δ | Original V0/V1 Δ | Original V1 weak | Original V1 worst 1s Δ | Gate |
|---|---:|---|---:|---:|---|
| P2-Q30-T1-QPC3-TF0-H2 | -29.015% | +1.096/+0.924 | 1 | -0.30817 | Reject |
| P2-Q35-T1-QPC3-TF0-H2 | -53.096% | +0.271/-0.219 | 5 | -0.83826 | Reject |
| P2-Q27-T1-QPC3-TF0-H2 | -8.464% | +1.572/+1.481 | 0 | -0.01876 | Reject |
| P2-Q25-T1-QPC3-TF0-H2 | +8.050% | +1.706/+1.668 | 0 | +0.25310 | Reject |
| P2-Q26.5-T1-QPC3-TF0-H2 | -4.565% | +1.551/+1.384 | 1 | -0.14411 | Reject |
| P2-Q26-T1-QPC3-TF0-H2 | -3.814% | +1.662/+1.412 | 2 | -0.31984 | Reject |
| P2-Q30-T1-QPC3-TF1-H2 | -32.802% | +1.263/+0.895 | 1 | -0.54270 | Reject |
| P2-Q27-T1-QPC3-TF1-H2 | -12.362% | +1.591/+1.497 | 0 | +0.30927 | Pass sample |
| P2-Q30-T1-QPC0-TF0-H2 | -4.565% | +1.781/+1.704 | 0 | +0.29625 | Pass sample |
| P2-Q30-T1-QPC1-TF0-H2 | -16.364% | +1.567/+1.299 | 1 | -0.27206 | Reject |

Independent sample: reference 71,374 B. Q27 TF1 -4.703% and Q30 TF1 -27.874%, all strict gates pass. Q30 was rejected on the first source, so Q27 TF1 is the conservative common candidate. The first reference sizes (75,464 and 71,374 B per 4s) are low and motivate a bounded low-byte reference trial, not a classification or automatic codec choice. No production evidence or deployment.

[Raw measurement data](av1-colored-low-light-lowbytes-quality-frontier.json).

## Actual preview: reject on a longer fixture

![Actual guarded rejection](av1-colored-low-light-lowbytes-quality-frontier-actual-rejection.svg)

The 48s extended colored texture exercises the proposed low-byte first-reference selection with real FFmpeg control flow (simulated local admission/semaphore/watchdog adapters). The first sampled window at 40s selected P2 Q27/H2/TF1 because the x265 Q26 reference was 81,732 B, then the candidate was 72,363 B (-11.463%). The filtered gate passed, but the original-scale V1 gate rejected decoded frame 93 (-2.372588 VMAF; one negative local block, worst -0.205500). Existing V0/SSIM/Y/Cb/Cr and FR CAMBI gates passed; that does not waive the extra model. The preview stopped after one window (73.043s). The source-selection draft is **not shipped**. Continue investigating settings with the strict gate intact.

[Raw guarded rejection](av1-colored-low-light-lowbytes-quality-frontier-actual-rejection.json).
