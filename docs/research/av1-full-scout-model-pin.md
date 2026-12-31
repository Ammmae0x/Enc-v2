# Pin the measured VMAF model in AV1 full-scout metrics

![Exact measured metric equivalence](av1-full-scout-model-pin.svg)

The [FFmpeg libvmaf documentation](https://ffmpeg.org/ffmpeg-filters.html#libvmaf) identifies v0.6.1 as the current implicit default. The full-scout comparator uses the v0 scale and its calibrated gates, but previously left that model choice implicit. Newer perceptual models are useful for offline research and have different output scores; a changed library default should not silently redefine the existing comparison. Explicitly select v0.6.1 in the only shared full-quality command builder. This is a reproducibility safeguard, not evidence that the deployed default has already changed.

Before/after actual pinned FFmpeg 8.1.3 runs used a neutral 4-second 320×180 24fps source and actual x265 Q26 and AV1 P5 Q34 encoded outputs. Both the standard filtered target and original scale-only target were measured. The exact builders were loaded independently with shared filter/cadence dependencies isolated. All 384 aligned metric rows match including all extra feature fields, all four pooled metric sets match, and both full-scout decisions are identical.

| Target | Encode | Frames | Mean VMAF | Frame metric digest (both variants) |
|---|---|---:|---:|---|
| filtered | x265 | 96 | 94.708823 | `ecc1bc7fba33440dd460ef141539545cbf5b17964c8da37bc8585dc467954989` |
| filtered | AV1 | 96 | 98.538004 | `c8411b976107214504d3d2c2ba2781e8b8b2661e8358124fad3d2481999fb51c` |
| scale-only | x265 | 96 | 94.489258 | `88a83200d0eb7bee23e7d71bc4b7441c9040547e359f2b51a1173171df78d218` |
| scale-only | AV1 | 96 | 98.405978 | `cbc6bf80ab0c93a1bde7e549d05f8160cca7485742d557024904783b1b5f5f90` |

Six direct builder controls verify that default, candidate, prefiltered, direct-seek and original-detail modes use the same explicit model. Six parameterized hosted regression cases added. No changed thresholds, settings, codec selection, memory admission, or deployment. [Exact measured rows](av1-full-scout-model-pin.json).
