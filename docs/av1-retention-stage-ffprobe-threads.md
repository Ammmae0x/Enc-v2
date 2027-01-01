# Faster native-10-bit retention stage witness without weakening proof

![Recorded FFprobe timing and RSS comparison](assets/av1-retention-stage-ffprobe-threads.svg)

## Why this matters

A distinct synthetic 1080p24 native 10-bit HEVC SDR scene (textured walls, shadows, camera-like pan and foreground occlusion) reached the lossless FFV1 staging step but the subsequent single-thread `ffprobe` frame witness exceeded the existing 12s deadline. This was an *inconclusive report*, not a rejected AV1 encode: no candidate was launched. Native low-bit counts modulo four are `[777892, 779876, 779649, 772983]`. The decoded source's full 288-frame native hash is `a72a11f6f7f34b6c6c5750475158ee409220f4c9b4ce2f91e2673254bd3d6e58`. Container bytes may differ across synthetic fixture generation, so the decoded hash is the identity witness.

![Actual decoded source C still, t=6s, reduced for illustration](assets/av1-retention-stage-source-c.jpg)

## Measurement

A single 79,016,901 B lossless native FFV1 staging file, six repeated local runs (1/2/2/1/1/2 decoder threads, two pinned cores), using the same existing ffprobe profile and decoded-frame PTS query. The measurement harness used a 30s observation deadline solely to measure the existing failure; the product's deadline remains **12s**.

| Decoder threads | Repeated elapsed times (s) | Median (s) | Peak child RSS (KiB) | 12s deadline |
|---|---|---:|---:|---|
| 1 | 14.145, 13.009, 12.833 | 13.009 | 45,316 | 0/3 |
| 2 | 5.491, 7.970, 6.654 | 6.654 | 53,452 | 3/3 |

The median stage witness latency fell 48.9%. All six runs have the same canonical decoded 96-frame profile/PTS JSON SHA-256 `a4e3ff0cc37cb19c7392fc58fe96e021aebc8f94a2c954c4e6f38ae42e12e2fb`. Peak child RSS increased by 8,136 KiB. These are local child process measurements, not Railway aggregate cgroup measurements.

## Narrow change

Only the freshly generated, native 1080p24 FFV1/10-bit retention stage can use two decoder threads. All other witnesses remain one-thread. Validate the expected FFV1 codec, 1920×1080 and native 10-bit pixel format, and refuse the opt-in on direct source offsets or alternate cadence. No new runtime codec profile, no automatic AV1 selection, and no new memory admission or timeout. The existing 320 MiB floor, bounded stdout, exact cadence, framehash/pixel and color verification remain unchanged. The 60s stage / 210s full report deadlines also remain unchanged.

Do not equate a completed stage witness with an AV1 quality pass. For example, the same-resolution experimental P3/Q30 follow-up on [independent gradient B](av1-retention-hevc10-24fps-independent2.md) had 25,595 B vs 38,587 B x265 Q26/LA14 (−33.67%), mean VMAF +5.194 / +3.218 and passed local cells/CAMBI, but V1 frame 5 lost 2.972109 points. Strict result remains REJECT. Neither that recipe nor this diagnostic improvement changes a production encoding decision.

[Raw repeated witness measurements](av1-retention-stage-ffprobe-proof.json).