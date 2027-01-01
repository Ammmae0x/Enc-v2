# AV1 900p retention: two independent flat-color motion holdouts

Two original, fully synthetic 12-second 1920×1080 H.264 30fps 8-bit BT.709 limited-range sources use different flat colors, line widths, grid spacing, moving overlay geometry and trajectories. Each 4–8s window (plus two additional non-overlapping Q40 windows per source at 0–4s and 8–12s) is losslessly staged and independently checked for exact source/staged decoded frame hashes and output cadence. Compare 720p x265 Q28/LA12 against 900p SVT P4 Q40 and Q38.5 with unchanged strict report-only quality gates. These fixtures are illustrative of flat-color moving graphics, not evidence for all animation, live footage, or a globally safe preset.

![Measured paired results](av1-flat-art-retention-holdout.svg)

| Fixture / candidate | x265 bytes | AV1 bytes | Saved | Mean VMAF Δ v0 / v1 | Worst FR CAMBI Δ | Encode seconds (x265 → AV1) | Gate |
|:--|--:|--:|--:|:--|--:|:--|:--|
| A · Q40 | 74,126 | 45,060 | 39.21% | +4.996 / +5.686 | 0.0000 | 6.08 → 16.08 | PASS |
| A · Q38.5 | 74,126 | 50,175 | 32.31% | +5.079 / +5.791 | 0.0000 | 5.01 → 16.59 | PASS |
| A · Q40 (0s) | 74,135 | 45,812 | 38.20% | +5.098 / +5.707 | -0.0401 | 6.26 → 15.73 | PASS |
| A · Q40 (8s) | 76,338 | 44,964 | 41.10% | +5.348 / +5.818 | 0.0000 | 5.24 → 15.50 | PASS |
| B · Q40 | 77,151 | 64,308 | 16.65% | +6.551 / +7.567 | -0.3673 | 6.51 → 21.41 | PASS |
| B · Q38.5 | 77,151 | 72,174 | 6.45% | +6.624 / +7.826 | -0.3487 | 6.96 → 21.00 | PASS |
| B · Q40 (0s) | 77,662 | 63,232 | 18.58% | +6.909 / +7.704 | -0.3234 | 9.43 → 23.20 | PASS |
| B · Q40 (8s) | 77,743 | 62,864 | 19.14% | +6.243 / +8.008 | -0.3438 | 7.47 → 21.10 | PASS |

All eight sample decisions had zero weak frames (both VMAF models), zero negative one-second metric windows across VMAF, float SSIM and all three PSNR channels, and non-increasing worst-second full-reference CAMBI. Q40 is the efficient candidate for these samples: 39.21% and 16.65% less video-only data, respectively. Q38.5 buys small additional mean VMAF but saves less. On source B, Q40 also passed the earlier and later windows with 18.58% and 19.14% savings. On source A, earlier and later windows saved 38.20% and 41.10%. Q40 passed all three non-overlapping windows on both independent sources, with 16.65–41.10% savings. This covers each 12-second synthetic source as three independently encoded 4-second windows, **not** a continuous 12-second output or evidence for a general preset. AV1 encodes were slower in this two-core lab; quality and compression, not speed, were the purpose of this report.

## Local resource replay

A separate replay of source B's center Q40 window retained the exact 77,151-byte reference and 64,308-byte candidate lengths, identical decoded source witness, all quality gates passed and cleanup completed. Each real command was launched by a fresh, separate wrapper; Linux `ru_maxrss` was read for its one child. These are per-tool peak resident sets, not aggregate container/cgroup memory:

| Local role | Peak RSS |
|:--|--:|
| x265 reference encode | 343,800 KiB (335.7 MiB) |
| AV1 Q40 candidate encode | 398,052 KiB (388.7 MiB) |
| Highest quality-metric process | 549,280 KiB (536.4 MiB) |

The candidate encode used 15.8% more peak process RSS than its reference; the quality-analysis process was larger than both. All commands were sequential in the local lab. Admission remains conservative and must include the bot's total live cgroup usage; the local peaks are not proof that a 1 GB Railway container can admit this scout.

## Actual source frames

The following stills are decoded from the regenerated synthetic H.264 fixtures at source second 6. The 360-frame decoded hashes were verified against the measured source files. They illustrate fixture diversity, not a visual comparison of the encoded outputs.

| Fixture A | Fixture B |
|:--:|:--:|
| ![Moving card, blue flat-color field](../assets/av1-flat-art-fixture-a.png) | ![Moving card, contrasting ochre and dark field](../assets/av1-flat-art-fixture-b.png) |

## Evidence boundaries and reproduction

[Raw measured JSON](av1-flat-art-retention-holdout.json) includes both exact source generator argument lists, source SHA-256 and decoded frame witnesses, all six local metric decisions, full-reference CAMBI and tool timing. Runner pinned to `0460e08ff75ef7f0b1b5b862200dfc64288257ea`; only candidate CRFs replaced locally. FFmpeg 8.1.3 / SVT 4.3, two lab cores, simulated admission. No production change, no Railway OOM certification, no long-video or natural-footage generalization.

A real, legally available silent video was also preflighted: [NASA Earth-from-orbit imagery, audio-removed Commons edition](https://commons.wikimedia.org/wiki/File:The_Sound_%26_Visions_of_Silence.webm). It is VP9 at exact 30000/1001 fps, not the current 30 fps H.264 profile, and lacks explicit color matrix/primaries/transfer. Its video-only stream was verified via ffprobe. It was excluded from the existing strict retention experiment; no forced frame-rate conversion, color assumption, or quality claim was made.
