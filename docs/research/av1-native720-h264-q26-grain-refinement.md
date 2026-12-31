# Native 720p60 AV1 grain refinement matched to x265 Q26

**Scope:** offline neutral 48-second synthetic sources, video-only 4-second samples. No production or preset changes. The Q26 reference matches observed Railway x265 fast/LA14/FT2/pools2 settings; this is not a Railway RAM measurement.

![Measured size and quality gates](av1-q26-grain-refinement.svg)

![Representative matching decoded frames](av1-q26-grain-decoded-crops.png)

## Late-window controls and grain refinement

The exact fractal source retained all local fidelity gates for both ungrained controls, but each had a positive full-reference CAMBI delta and was rejected, including a very small +0.000350 worst-second increase. Grain strength 4 with denoise disabled reduced the banding delta to exactly zero without increasing size beyond the x265 reference. No quality gate was rounded or weakened.

| Source / offset | Candidate | x265 bytes | AV1 bytes | Δ size | Original VMAF V0 / V1 Δ | FR CAMBI mean / worst Δ | Weak / negative metric windows | Encoder s | Local peak KiB | Strict sampled result |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---|
| fractal late controls 40s | P4-Q39-T0-QPC3-TF0-H2 | 1,616,282 | 1,476,837 | -8.628% | +2.606 / +1.626 | +0.000088 / +0.000350 | 0 / 0 | 32.406 | 223,520 | Reject |
| fractal late controls 40s | P3-Q38.25-T1-QPC3-TF0-H2 | 1,616,282 | 1,539,093 | -4.776% | +3.398 / +2.124 | +0.000471 / +0.001885 | 0 / 0 | 66.619 | 225,660 | Reject |
| fractal late refinement 40s | P4-Q39-T0-QPC3-TF0-H2-G4 | 1,616,282 | 1,500,433 | -7.168% | +2.602 / +1.648 | +0.000000 / +0.000000 | 0 / 0 | 59.947 | 223,384 | Pass |
| fractal late refinement 40s | P4-Q38.5-T0-QPC3-TF0-H2-G4 | 1,616,282 | 1,558,453 | -3.578% | +2.783 / +1.826 | +0.000000 / +0.000000 | 0 / 0 | 59.711 | 223,420 | Pass |
| fractal holdout 7s | P4-Q39-T0-QPC3-TF0-H2-G4 | 1,249,431 | 1,148,141 | -8.107% | +3.287 / +2.323 | +0.000000 / +0.000000 | 0 / 0 | 55.490 | 224,832 | Pass |
| fractal holdout 24s | P4-Q39-T0-QPC3-TF0-H2-G4 | 1,472,654 | 1,391,975 | -5.478% | +2.621 / +2.276 | +0.000000 / +0.000000 | 0 / 0 | 61.777 | 224,096 | Pass |
| gradient/grid independent 24s | P4-Q39-T0-QPC3-TF0-H2-G4 | 173,275 | 117,504 | -32.186% | +0.402 / -0.101 | +0.000000 / +0.000000 | 70 / 6 | 40.114 | 224,380 | Reject |

Fractal source exact shared P4/Q39/T0/QPC3/H2/TF0/G4 recipe: aggregate sampled size -6.865%, 3/3 strict passes; all samples are below the conservative 90-second study target (actual Q26 native720p60 encoder cap is 120 seconds, Q28 is 90 seconds), but an actual full scout must still verify total deadline, memory and identity.

Independent gradient/grid 24s holdout: -32.186% size, original VMAF V0/V1 +0.402/-0.101, 70 weak and 6 negative local metric observations; strict reject; do not generalize the fractal recipe.

## Reproduction and interpretation

- FFmpeg 8.1.3 / SVT-AV1 4.3, local two-core run. Fractal source 2880 packets SHA-256 53fa7bf85f87834a9e91bb3d1be7b9fb9d5c4a1042b9bb7d222e199a81a1b2df; independent gradient/grid source 2880 packets SHA-256 45078cd67b39e382765bdf241adf0c72420eec4a18bbd221c7723ad662dca9be. Both 1280×720 native 60 fps, limited BT.709 H.264 8-bit. Exact normalized cadence, staged-decoded frame hashes and source/target colour checks retained.
- Filtered and original references, both v0.6.1 and v1.0.16_3d0h VMAF, float SSIM and Y/Cb/Cr PSNR local 1-second windows, original-reference FR CAMBI. Counts sum across measured references/models and metrics rather than unique frames.
- Grain 4 is tested without denoising; the representative crops are actual matched decoded frames, not necessarily the worst metric frame.
- Local process peak is not container total; no source-specific claim implies full-length or arbitrary-video quality, speed or live RAM safety.

[Exact machine-readable measurements and sanitized argv](av1-q26-grain-evidence.json).

The independent gradient/grid weak-frame counts were 16/13 (filtered V0/V1) and 18/23 (original V0/V1), respectively. The original V1 mean declined 0.1011 despite the large size reduction; its worst one-second VMAF delta was −1.055762. This is precisely the kind of source-dependent failure the dual-reference and dual-model gates must prevent.
