# Continuous same-resolution native 10-bit AV1: Q28 rescues one textured source

![Measured continuous encodes and the three strict quality windows](assets/av1-retention-hevc10-textured-continuous-p2.svg)

Follow-up to [the four-second P2/Q30 result and independent dark-gradient rejection](av1-retention-hevc10-24fps-same720-p2.md). On synthetic textured source C, isolated centered P2/Q30 passed, but one full **12-second continuous** encode failed strict banding in the first four-second window. Reducing CRF to 28 (not relaxing any quality gate) recovered all three windows, retaining stronger compression than the fixed observed x265 reference.

![Actual decoded source C at t=6s](assets/av1-retention-stage-source-c.jpg)

The same directly generated 1080p24 HEVC10 SDR scene, with exact decoded native 288-frame identity `a72a11f6f7f34b6c6c5750475158ee409220f4c9b4ce2f91e2673254bd3d6e58`, 237,764,168 B unfiltered FFV1 stage and exact matching 288 source/stage/reference/candidate decoded PTS; exact source/stage hashes. Both outputs are 720p and assessed on the original 1080p display. Fixed x265 Q26/LA14/GOP96/filter2 reference produced the same 299,228 bytes on both runs. Candidate uses SVT-AV1 P2, governed LP1/lookahead8/H4/tune1/QPC3/luma-bias10/TF0. All frame/window thresholds are unchanged.

| Candidate | Full video bytes | Savings | 0–4s | 4–8s | 8–12s | Overall |
|---|---:|---:|---|---|---|---|
| P2 Q30 | 184,563 | 38.320% | REJECT (FR CAMBI) | PASS | PASS | REJECT |
| P2 Q28 | 204,196 | 31.759% | PASS | PASS | PASS | PASS (source C only) |

| Candidate / window | Mean VMAF v0/v1 delta | Weak frames v0/v1 | Negative local cells | Worst 1s FR CAMBI delta |
|---|---:|---:|---:|---:|
| Q30 / 0–4 | +6.165 / +3.773 | 0/0 | 0 | +0.000002316930167 |
| Q30 / 4–8 | +6.719 / +4.600 | 0/0 | 0 | −0.000000041667 |
| Q30 / 8–12 | +6.479 / +7.688 | 0/0 | 0 | −0.000000625 |
| Q28 / 0–4 | +6.853 / +4.555 | 0/0 | 0 | 0 |
| Q28 / 4–8 | +7.253 / +5.092 | 0/0 | 0 | −0.000000041667 |
| Q28 / 8–12 | +6.962 / +8.125 | 0/0 | 0 | −0.000000625 |

Q30's positive FR CAMBI is numerically tiny; it is a **strict gate failure**, not a claim that a visible difference was perceptually established. Do not round it away. Q28 costs 19,633 bytes more than Q30, but remains 31.759% smaller than x265 and clears every gate. On two pinned local cores, Q30 reference/candidate were 33.555/146.718s, peak child 386,636/350,444 KiB; Q28 reference/candidate 47.318/212.976s, peak child 386,556/348,964 KiB. The local times are run-specific, not a clean cross-run speed comparison or a Railway aggregate RAM claim.

The continuous offline harness explicitly scales the disposable stage cap and individual tool deadlines by 3× for the 12s proof (503,316,480 B stage limit); no bot timeout/cap/command eligibility changes. Existing exact 4s per-window decision is reused without threshold adjustment. Source B rejected P2/Q30 in the independent short window and this C result does not prove B/Q28, real camera footage, HDR, longer videos, or production AV1. **Keep global fallback and defaults unchanged.** [Full raw evidence](av1-retention-hevc10-textured-continuous-p2-proof.json).