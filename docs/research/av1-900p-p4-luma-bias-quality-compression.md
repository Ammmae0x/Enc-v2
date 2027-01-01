# AV1 quality-first: 900p at the 720p x265 byte budget

![Measured size and quality frontier](av1-900p-p4-luma-bias-quality-compression.svg)

![Actual paired decoded 1080p-display crops](av1-900p-p4-luma-bias-quality-compression-crops.jpg)

Exploratory resolution-retention comparison, not identical-output-geometry codec efficiency. Source A is the exact 8-second 1080p30 synthetic pan fixture that previously exposed weak frame 105. Source B is a different 48-second 1080p30 neutral synthetic pan/grid/noise stream with distinct motion, contrast, grid, noise seed and explicit BT.709 metadata; only its middle 8-second, 240-frame window was evaluated using lossless FFV1 staging after accurate seek. The first stream-copy attempt failed the exact frame-count gate and produced no measurements. x265 uses CRF26 fast LA14 with the established 720p Lanczos+denoise chain. AV1 P4 uses 900p Lanczos (no added denoise), 10-bit, Tune1, QPC3, H4, LP1, LA8, luminance-qp-bias=10 with the existing bounded command governor. The exact normalized frame PTS match within each window. Both models are compared to original 1080p display pixels, not a downscaled reference. Source A was regenerated using its original untagged color setup for exact comparison; source B is explicitly tagged BT.709 throughout. The two samples are not a color-accuracy benchmark.

| Source | Variant | Bytes | Size Δ | VMAF v0.6.1 Δ | VMAF v1.0.16 Δ | Weak / local negative V0,V1 | FR CAMBI worst 1s Δ | Encoder sec / RSS KiB | Verdict |
|---|---|---:|---:|---:|---:|---|---:|---|---|
| A | x265 CRF26 720p | 1696001 | — | — | — | — | — | 16.565 / 388740 | Reference |
| A | AV1-P4-Q40.75-900p-LumaBias10 | 1682183 | -0.814740% | +5.302840 | +4.397001 | 0/0, 0/0 | +0.000000 | 78.203 / 471220 | Sample pass |
| A | AV1-P4-Q41.25-900p-LumaBias10 | 1575930 | -7.079654% | +5.136886 | +4.212379 | 0/0, 0/0 | +0.000000 | 70.406 / 471304 | Sample pass |
| A | AV1-P4-Q42-900p-LumaBias10 | 1424367 | -16.016146% | +4.776376 | +3.847491 | 1/0, 1/0 | +0.000000 | 63.324 / 471568 | Reject |
| B | x265 CRF26 720p | 2288942 | — | — | — | — | — | 22.842 / 379520 | Reference |
| B | AV1-P4-Q41.25-900p-LumaBias10 | 2392863 | +4.540133% | +6.570193 | +4.917857 | 0/0, 0/0 | +0.000000 | 102.648 / 459980 | Reject |
| B | AV1-P4-Q42-900p-LumaBias10 | 2125475 | -7.141596% | +5.693799 | +4.454281 | 0/0, 0/0 | +0.000000 | 117.742 / 459264 | Sample pass |

**No common recipe yet.** Q41.25 passes A but exceeds B's byte budget. Q42 passes B but on A frame 105 at 3.5 s loses 2.016755 VMAF v0 and 2.158091 VMAF v1 despite the positive means. The strict frame-tail gate is preserved. The selected crop is that exact frame; the crop alone is not the quality proof. Both source-specific accepted samples save about 7.1% bytes while preserving more source resolution. Against the observed x265 Q26 reference only; production sometimes uses Q28/LA12/FT1 and a separate benchmark is needed.

The first source is a refinement, not independent evidence; the second is only one sampled window, not the full 48 seconds. The gate requires non-increased bytes, exact cadence, zero frames losing more than two VMAF points in either model, all five quality metrics non-negative in every one-second window, and non-increased full-reference CAMBI mean and worst one-second banding. Local FFmpeg RSS does not equal Railway cgroup memory, and dual-model inference may use more memory than the encoder. No global qualification, runtime activation or production changes.

[Raw exact source signatures, commands, metrics and gates](av1-900p-p4-luma-bias-quality-compression.json).
