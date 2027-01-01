# Same-resolution native 10-bit AV1: textured pass, dark gradient holdout reject

![Measured size and strict quality outcomes](assets/av1-retention-hevc10-24fps-same720-p2.svg)

[The native 10-bit stage-witness optimization](av1-retention-stage-ffprobe-threads.md) made the previously inconclusive textured source C evaluable without increasing the 12s FFprobe timeout. The isolated lab uses the same actual source/display/PTS/pixel/hash checks as the report, with AV1 geometry fixed to 1280×720 and experimental P2 or P3/Q30/H4/TF0 instead of the supported report-only 900p profile. This is **offline evidence**, not a new bot command, default, or automatic encoder rule.

![Decoded synthetic textured source C at t=6s](assets/av1-retention-stage-source-c.jpg)

Source C is a procedural scene with textured walls, shadows, foreground occlusions and pan; source B is the [independent dark gradient previously measured](av1-retention-hevc10-24fps-independent2.md). They are distinct directly generated 1080p24 true 10-bit HEVC SDR clips, verified by their full 288-frame decoded native SHA-256 values (`a72a11f6f7f34b6c6c5750475158ee409220f4c9b4ce2f91e2673254bd3d6e58` and `ca11473d6f1eb583e24341339896dca7996fc9be53df2b56bebd224853a09bfd`). The measured centered sample is 4–8s (96 decoded frames). Fixed 720p x265 reference: Q26/LA14/GOP96, filter2, based on the observed Railway command. Candidate output is also 720p. Metrics are evaluated on the common 1080p display. AV1 uses LP1/lookahead8/H4/`tune=1`/`qp-scale-compress-strength=3`/`luminance-qp-bias=10`/`tf-strength=0`.

| Source / candidate | x265 video bytes | AV1 video bytes | Savings | Mean VMAF v0/v1 | Weak v0/v1 | FR CAMBI / local gates | Strict verdict |
|---|---:|---:|---:|---:|---:|---|---|
| C textured P2 Q30 | 100,904 | 60,983 | 39.563% | +6.911 / +4.643 | 0/0 | passed | PASS |
| B dark gradient P3 Q30 | 38,587 | 25,595 | 33.669% | +5.194 / +3.218 | 0/1 | passed | REJECT |
| B dark gradient P2 Q30 | 38,587 | 24,240 | 37.181% | +6.420 / +4.717 | 0/1 | passed | REJECT |

For C, the real patched FFV1 stage witness completed using two decoder threads in 7.891s, before the existing 12s timeout; source and encoded output queries used one thread. Both actual encodes and all four metric runs finished. P2 candidate took 57.847s vs x265 17.811s (local two-core experiment), and peak encoder child RSS was 315,228 vs 383,416 KiB. The mean FR CAMBI delta was −0.0000001875 and the worst second 0; no negative local quality cells. It passed **only that four-second sample**.

The B P2 recipe improved the average and saved more bytes relative to P3, but **the same VMAF v1 frame 5 still failed** (P3 −2.972109, P2 −3.253042). The P2 candidate took 40.970s, peak encoder child RSS 309,648 KiB, and worst FR CAMBI was −0.000468875. A slower preset and higher average VMAF do not guarantee that an isolated low-contrast frame is preserved. B remains rejected, and tested P2 must not be activated generally.

All values are measured local synthetic video-only evidence, not natural footage, on-container OOM validation, or full-length output. The separate P3 run had a brief overlapping neutral test, so no clean P2/P3 speed comparison is claimed. Next decision requires additional independent scenes and continuous full-window coverage without loosening thresholds. [Exact raw proof](av1-retention-hevc10-24fps-same720-p2-proof.json).