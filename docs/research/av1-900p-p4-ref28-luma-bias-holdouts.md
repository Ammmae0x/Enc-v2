# AV1 900p against the observed x265 CRF28 720p budget

![Measured strict gate chart](av1-900p-p4-ref28-luma-bias-holdouts.svg)

![Actual matched decoded detail crops](av1-900p-p4-ref28-luma-bias-holdouts-crops.jpg)

Quality-first, report only. The x265 reference reproduces the observed CRF28 fast, LA12, FT1, pools2 settings with 720p Lanczos + hqdn3d and 10-bit encode. Candidate P4/LumaBias10/900p/Tune1/QPC3/H4/LP1/LA8 uses Lanczos without denoise and bounded governor. This evaluates higher resolution retention, not same-geometry codec efficiency. Two neutral synthetic 1080p30 sources: A is the exact eight-second pan replay; B is the exact 48-second BT.709 synthetic pan/grid/noise source. B uses accurate-seek, lossless FFV1 staging at 4, 24, 40s. Within each window both outputs use the same staged source and exact normalized PTS. A retains its original untagged color metadata; B is explicitly BT.709. Not a color-accuracy benchmark.

| Window | Variant | Bytes | Size Δ | VMAF V0 Δ | VMAF V1 Δ | Weak/local negative V0,V1 | Worst FR CAMBI Δ | Encoder s/peak KiB | Gate |
|---|---|---:|---:|---:|---:|---|---:|---|---|
| A | x265-Q28-720p | 1217582 | — | — | — | — | — | 19.393 / 372508 | Reference |
| A | AV1-P4-Q43.75-900p-LumaBias10 | 1072012 | -11.955663% | +6.057875 | +5.039356 | 0/0, 0/0 | +0.000000 | 74.246 / 470824 | Sample pass |
| B4 | x265-Q28-720p | 1768055 | — | — | — | — | — | 29.056 / 356860 | Reference |
| B4 | AV1-P4-Q43.75-900p-LumaBias10 | 1683346 | -4.791084% | +8.215398 | +5.685616 | 0/0, 0/0 | +0.000000 | 116.265 / 456388 | Sample pass |
| B24 | x265-Q28-720p | 1657911 | — | — | — | — | — | 21.313 / 362524 | Reference |
| B24 | AV1-P4-Q43-900p-LumaBias10 | 1775775 | +7.109187% | +8.282366 | +6.192341 | 0/0, 0/0 | +0.000000 | 108.11 / 460148 | Reject |
| B24 | AV1-P4-Q43.75-900p-LumaBias10 | 1541000 | -7.051705% | +7.507967 | +5.751148 | 0/0, 0/0 | +0.000000 | 111.296 / 459228 | Sample pass |
| B40 | x265-Q28-720p | 1841639 | — | — | — | — | — | 27.08 / 356528 | Reference |
| B40 | AV1-P4-Q43.75-900p-LumaBias10 | 1703611 | -7.494846% | +8.266371 | +5.690620 | 0/0, 0/0 | +0.000000 | 101.673 / 457100 | Sample pass |

All comparisons use both VMAF models against original 1080p display pixels, whole one-second blocks for five quality metrics, per-frame loss threshold −2 and full-reference CAMBI mean/worst local blocks. Per-frame diagnostics in JSON record any rejected indices. Local encoder RSS is not whole Railway cgroup; the production cap leaves less headroom than this isolated FFmpeg process. No operational admission, global recipe or activation.

Q43.75 passes 4/4 sampled windows (A, B4, B24, B40). Sampled aggregate bytes 6485187 → 5999969 (-7.481943%). Aggregate size cannot override any failed local gate. The three B sample windows are not the full 48s source.

[Exact source and output signatures, commands, metrics, timings, and fixture generation details](av1-900p-p4-ref28-luma-bias-holdouts.json).
