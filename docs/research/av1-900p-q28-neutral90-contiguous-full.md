# AV1 900p Q28 reference: contiguous 24s vs full 90s synthetic clip

![Measured full clip decision](av1-900p-q28-neutral90-contiguous-full.svg)

![Actual matched image crops](av1-900p-q28-neutral90-contiguous-full-crops.jpg)

Distinct neutral 1080p30 H.264 grid-free mixed-contrast/noise source, exact SHA-256 fixture reproduced from a prior local research checkpoint. 24s offset16 samples contrast onset, using accurate seek/lossless FFV1. The full90 comparison encodes the original H.264 file directly. The two outputs within each evaluation have exactly aligned normalized decoded PTS. x265 reference equals observed Q28 fast/LA12/FT1/pools2, Lanczos + established denoise to 720p, compared to AV1 900p Lanczos with no denoise, P4 Q43.75 LumaBias10 Tune1 QPC3 hierarchical 4 LP1 LA8 under bounded governor. Full original 1080p common display comparison; this is resolution retention, not same-size geometry codec efficiency. Source color metadata is retained untagged; not a color-accuracy claim.

| Scope | Reference B | AV1 B | Δ size | Mean VMAF V0/V1 Δ | Weak / local negative V0,V1 | Worst FR CAMBI Δ | Encoder seconds x265 → AV1 | Peak KiB x265 → AV1 | Gate |
|---|---:|---:|---:|---|---|---:|---|---|---|
| 24s | 2228463 | 1433473 | -35.674364% | +4.216547/+3.433445 | 0/0, 0/0 | +0.000000 | 49.023 → 103.065 | 353592 → 456352 | PASS |
| 90s | 8997248 | 6404851 | -28.813222% | +4.828686/+3.884492 | 0/0, 0/0 | +0.000000 | 131.717 → 432.678 | 374640 → 474328 | PASS |

Both model means, each one-second local VMAF/SSIM/Y/Cb/Cr block, paired weak frame counts, FR CAMBI mean and worst, and exact normalized PTS must pass along with bytes. The full synthetic clip is a stronger scope than a sample but it does not qualify other real videos or production cgroup memory. No runtime preset or admission changed.

[Exact raw source/output signatures, commands, paired metrics and timings](av1-900p-q28-neutral90-contiguous-full.json).
