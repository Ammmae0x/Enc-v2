# 900p AV1 on a distinct pan/texture holdout

![Measured quality, compression and banding](av1-quality-first-900p-pan-holdout-p5.svg)

![Actual decoded display crops](av1-quality-first-900p-pan-holdout-p5-actual-crops.svg)

The candidate from the grid refinement is tested without retuning on an independent neutral pan/texture fixture. 2304×1296 testsrc2 cropped to moving 1920×1080 at 30fps for 8 seconds, sinusoidal offsets with periods distinct from the earlier pan research, contrast/brightness change 2–6s, 31×21 grid, temporal/uniform noise amount5 seed927451, H.264 CRF18 8-bit. All 240 exact normalized decoded PTS match. Same x265 Q26 720p scale+standard denoise reference. Actual governed SVT AV1-P5-Q40.5-900p, scale-only. Both measured against decoded native 1080p source at common 1080p display. The [VMAF v1 guide](https://github.com/Netflix/vmaf/blob/master/resource/doc/models_v1.md) documents encode-size/bit-depth overrides; the exact V1 CAMBI feature key was verified, and a separate V0 full-reference CAMBI uses the validated encode-side geometry with cambi_source and cambi_full_reference rows.

**Original size and five-metric sample gate: REJECT. Exploratory banding gate: PASS.** Output bytes 1,696,001 → 1,414,888 (-16.575%).

| Model | x265 mean VMAF | AV1 mean VMAF | Mean Δ | Weak frames | Negative 1s blocks V/S/Y/Cb/Cr | Worst 1s Δ |
|---|---:|---:|---:|---:|---|---:|
| vmaf_v0.6.1 | 82.496223 | 86.622246 | +4.126023 | 1 | 0/0/0/0/0 | +2.784536 |
| vmaf_v1.0.16_3d0h | 84.065033 | 87.344103 | +3.279070 | 1 | 0/0/0/0/0 | +1.871061 |

Full-reference CAMBI mean Δ +0.000000, worst 1s Δ +0.000000; both should be nonpositive in the extra exploratory guard. Local FFmpeg encode peak 388,344 → 458,852 KiB, 43.136 → 51.454s. Speed is secondary to quality/size. No production activation, no memory guarantee or general video-quality proof. [Exact measurements](av1-quality-first-900p-pan-holdout-p5.json).

## Decision

The fixed P5 Q40.5 recipe retained its substantial byte savings on the independent source (16.575% smaller), with mean native-display quality gains in both models and no negative one-second blocks. However, **each model detected one weak paired frame**, so the strict quality gate rejects the configuration. Do not assume those weak frames are the same frame: this run recorded counts, not indices. Full-reference CAMBI remained zero for both actual encodes despite a small no-reference increase; it detected no additional banding on this artificial source, which does not establish banding safety for dark gradients. The prior grid passed, the independent pan did not. Keep the current resolution/default and investigate a slightly lower CRF or a targeted temporal-detail recipe before generalizing.
