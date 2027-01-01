# True 10-bit gradient quality frontier: offline refinements

![Actual decoded source and matched byte/quality gates for each recipe](assets/av1-retention-hevc10-24fps-frontier.svg)

Follow-up to [the native 10-bit gradient holdout](av1-retention-hevc10-24fps-gradient.md). All comparisons use exactly the same decoded 288-frame synthetic source witness `5a6a0b270432fb82a8802649bc4c7a65761b5ef8414410da38e315ddaa7525a8`, 4–8s 96 native decoded frames, correct geometry, colour, timestamps, native FFV1 10-bit pixel witness, and the fixed x265 Q26/LA14/GOP96, 40,011 B 720p reference versus SVT-AV1 P4 900p.

Q43.75 and Q40 were already-supported opt-in report profiles; Q36/Q34.5 and the TF0/hierarchy variants were isolated offline experiments. The temporary candidate map and recipe wrapper are not production commands or new eligibility. All use governed LP1 and lookahead 8. The existing exact per-window dual-VMAF, weak-frame, local SSIM/PSNR, FR CAMBI and size gates remain unchanged.

| Candidate | Video bytes | Savings | Mean VMAF v0/v1 | Weak frames v0/v1 | Negative local cells | FR CAMBI | Verdict |
|---|---:|---:|---:|---:|---:|---|---|
| Q43.75 H4 default TF | 16,429 | 58.939% | +0.017 / +1.631 | 12/9 | 3 | rejected | REJECT |
| Q40 H4 default TF | 20,719 | 48.217% | +1.756 / +3.251 | 4/7 | 1 | rejected | REJECT |
| Q36 H4 default TF | 24,363 | 39.109% | +3.075 / +3.232 | 3/17 | 0 | passed | REJECT |
| Q34.5 H4 default TF | 26,673 | 33.336% | +3.829 / +3.993 | 1/6 | 0 | passed | REJECT |
| Q36 H4 TF0 | 24,954 | 37.632% | +3.917 / +5.569 | 0/6 | 0 | passed | REJECT |
| Q36 H2 TF0 | 23,995 | 40.029% | +2.588 / +2.780 | 0/12 | 0 | passed | REJECT |
| Q34.5 H4 TF0 | 26,911 | 32.741% | +4.409 / +4.651 | 0/3 | 0 | passed | REJECT |

- Q36 H4 default TF: worst one-second VMAF v0/v1 +1.031980/+2.454838; worst FR CAMBI -0.005711; local AV1 encode 13.650s, peak AV1 / metric child 404,104/367,444 KiB.
- Q34.5 H4 default TF: worst one-second VMAF v0/v1 +1.983576/+1.639195; worst FR CAMBI -0.009654; local AV1 encode 18.072s, peak AV1 / metric child 404,816/367,660 KiB.
- Q36 H4 TF0: worst one-second VMAF v0/v1 +2.367338/+3.690272; worst FR CAMBI -0.004673; local AV1 encode 17.147s, peak AV1 / metric child 404,712/372,544 KiB.
- Q36 H2 TF0: worst one-second VMAF v0/v1 +1.268082/+1.320293; worst FR CAMBI -0.011362; local AV1 encode 13.947s, peak AV1 / metric child 328,008/357,604 KiB.
- Q34.5 H4 TF0: worst one-second VMAF v0/v1 +3.085006/+2.195190; worst FR CAMBI -0.007266; local AV1 encode 13.389s, peak AV1 / metric child 406,000/360,768 KiB.

A key finding is that lowering CRF from Q40 to Q36 removed local negative windows and the positive CAMBI window, but the second VMAF model had **17** weak frames, compared with 7 at Q40. Q34.5 still had 1/6 weak frames. This is precisely why strict paired per-frame evidence is retained, not averaged or replaced with file-size claims. The TF0 experiments examine a targeted parameter change at the same CRF, not a threshold relaxation. Q36/H4/TF0 reduced weak frames from 3/17 to 0/6 with only 591 additional bytes. Changing its hierarchy to H2 recovered 959 bytes but increased secondary weak frames to 12. Both remain rejected. The separate Q34.5/H4/TF0 repeat added only 238 bytes relative to default TF at the same Q and reduced weak frames from 1/6 to 0/3, while retaining all local and CAMBI passes. It still fails the required zero-weak-frame gate.

No tested recipe passed every gate. Keep the x265 fallback for this difficult source class; lowering quantization or changing temporal/hierarchy parameters is not sufficient evidence of safe broad AV1 use.

All evidence concerns synthetic native 10-bit SDR only; the file sizes are video-only, and child-process RSS is not Railway aggregate memory. No active encoder, preset, queue, admission floor, app state, or deployment has been changed.

[Raw measured proof](av1-retention-hevc10-24fps-frontier-proof.json).
