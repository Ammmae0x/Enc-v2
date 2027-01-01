# AV1 dark scene transition: prefilter and keyframe-request holdouts

Follow-up to [dark scene transition](av1-dark-transition-holdout.md): does adding mild or reference-strength temporal/spatial denoise to the **900p P4 Q39** candidate remove post-cut gradient regressions? All four candidates use the same generated 12-second 1080p30 source, same 4–8s report-only window, and each is compared with its own 720p x265 Q28/LA12 reference. The cut is at window second 2.

![Measured transition decision map](av1-dark-transition-prefilter.svg)

| AV1 candidate | Bytes (x265 25,355) | Saved | Mean VMAF Δ v0 / v1 | Weak v1 frames | Negative 1s windows v0 / v1 | Worst FR CAMBI Δ | Outcome |
|:--|--:|--:|--:|--:|:--|--:|:--|
| Mild denoise | 23,002 | 9.28% | +10.957 / +11.057 | 1 | [2,3] / [3] | +0.7262 | REJECT |
| Reference-strength denoise | 22,677 | 10.56% | +11.226 / +11.486 | 0 | [2,3] / [3] | +0.8177 | REJECT |
| P4 Q39, request cut keyframe | 21,769 | 14.14% | +11.122 / +11.478 | 0 | [2,3] / [3] | +0.6926 | REJECT |
| P4 Q38.5, request cut keyframe | 22,659 | 10.63% | +11.093 / +11.174 | 0 | [2,3] / [3] | +0.6807 | REJECT |

Mild filter `hqdn3d=0.6:0.6:2:2` saved 9.28% but one newer-model weak frame (81, −2.037 VMAF) and post-cut regressions in both VMAF models remain. Reference-strength `hqdn3d=1.2:1.2:4:4` removed the weak frame and saved 10.56%, yet worsened worst-second banding and retained the same negative local windows. Both failed the quality and FR CAMBI gates. Positive average VMAF does not qualify either candidate.

Two additional trials requested `-force_key_frames 2.000` at the known scene cut. Neither improved the local-window decision: both retained negative post-cut VMAF windows and positive worst-second full-reference CAMBI deltas despite saving 14.14% and 10.63%. The original output packet keyframe positions were not captured. A separate exact decoded-source Q39 replay now verifies that the request actually inserts a cut keyframe: both packet flags and decoded frame flags show `0.000` and `2.000` seconds, compared with `0.000` only for the no-request control. Both replays contain 120 decoded frames; the forced replay has the same 21,769-byte length as the earlier rejected metric run. This corroborates the Q39 request, but does not prove identical earlier output bytes or the Q38.5 keyframe placement.

## Grain synthesis: bounded feasibility check

Two further Q39 candidates requested `film-grain=4` or `film-grain=8`, both with `film-grain-denoise=0`. On the same exact decoded source, the x265 reference encodes completed in 10.89s and 10.70s respectively; each AV1 candidate reached the existing **80-second** encode deadline (80.139s and 80.084s). Cleanup completed in both trials. Neither produced a quality or size decision. These results are **inconclusive**, not quality failures or production OOM evidence; do not extend the production scout timeout or promote grain synthesis based on them.

## Measurement boundaries

All four trials shared an exact decoded-frame witness (360 source frames, SHA-256 `1f1c97554f1451f9ee137886e9c53db9e956d13c23d5a16655cb24ef95bfdd5e`), and each used its own independently encoded 25,355-byte x265 reference. The original synthetic gradient generator is documented in the prior study; this run used the same recipe. The source container SHA-256 and all metric results, including bounded-tool timing and cleanup verification, are recorded in [raw JSON](av1-dark-transition-prefilter.json). The shared decoded witness supports the four present trials, not an assumed identical source across prior runs.

Actual local FFmpeg 8.1.3/SVT 4.3 commands, two lab cores, report-only, simulated local RAM admission. This does not establish Railway memory safety, natural-footage performance, or a global AV1 preset. Keep the existing paired quality/size, alignment, local-window and memory gates. Do not promote denoise as a fix for dark cuts; the packet replay corroborates the Q39 cut insertion, with no qualified improvement; further experiments should target local banding/gradient behavior rather than only changing CRF.
