# Native HEVC10 24fps continuous retention holdout

![Measured continuous AV1 compression and all three adjacent-window quality deltas](assets/av1-retention-hevc10-24fps-continuous.svg)

Follow-up to the [4-second report-only HEVC10 option](av1-retention-hevc10-24fps-report.md). Rather than extrapolating three independent samples, this local experiment generates one continuous 12-second synthetic source and exactly one uninterrupted encode for each codec. The same 1080p24 HEVC 10-bit source family B is reused; its decoded witness matches the independent source from the previous report. The source was 8-bit-authored synthetic art generated into 10-bit YUV, not camera-native HDR or natural video.

The isolated offline stage verifies all **288 native decoded frame hashes and normalized PTS**, original-display geometry and color, and identical decoded output timelines. The 12-second experiment explicitly uses a longer local-only time budget; the production 4-second runner and memory admission/deadline configuration are unchanged. The actual existing 4-second decision function is applied to each adjacent 96-frame subset of the continuous encodes. It still checks both VMAF models, six per-window metrics, weak frames, CAMBI and the continuous file's size. No per-window fallback, separate encodes, or averaging is used to conceal a negative window.

## Compression and quality

| Whole video-only encode | Bytes | Encode seconds | Local peak child RSS (KiB) |
|---|---:|---:|---:|
| x265 fast Q26/LA14 720p, pools2, filter2, GOP96 | 264,243 | 25.065 | 379,276 |
| AV1 P4 Q43.75 900p, governed lp1 | 113,664 | 51.231 | 467,756 |

Video-only bytes decrease **56.985%**, retaining 900p output compared with the 720p reference. Quality is measured on the original display; the source hashes and timestamps are identical, no audio is included.

| Window | Mean VMAF v0 delta | Mean VMAF v1 delta | Weak frames v0/v1 | Negative local cells | Full-reference CAMBI |
|---|---:|---:|---:|---:|---:|
| 0–4s | +5.240 | +5.734 | 0 / 0 | 0 | Pass |
| 4–8s | +5.235 | +5.356 | 0 / 0 | 0 | Pass |
| 8–12s | +4.581 | +5.077 | 0 / 0 | 0 | Pass |

Source/stage 288-frame decoded witness SHA-256: `3738a97802048470c21114f5a9c386b1b6a940c84d61a3e3eed1feb4b71deb40`. Stage: 21,997,176 B. Peak metric child: 365,344 KiB. Local child RSS is not total Railway memory. These results are limited to this synthetic source family and 12-second experiment. They do not show that AV1 is superior for all HEVC10 sources or safe for general production activation. No encoder preset/queue/deployment change.

[Raw measured continuous proof](av1-retention-hevc10-24fps-continuous-proof.json).
