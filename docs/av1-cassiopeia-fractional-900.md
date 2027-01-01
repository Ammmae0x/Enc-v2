# Known-color 29.97 fps scientific image holdout: 900p AV1 still fails banding

Source: [Cassiopeia A Light Echoes Time-lapse, NASA Science](https://science.nasa.gov/asset/webb/cassiopeia-a-light-echoes-time-lapse/); credit NASA, ESA, CSA, STScI, Jacob Jencson (Caltech/IPAC), Joseph DePasquale (STScI). This is genuine processed astronomical imagery, not a generated test pattern or a typical camera video. The specific 1080p download has a single video stream and no audio, H.264/yuv420p, 1920×1080, SAR 1:1, progressive, explicit TV/BT.709 matrix, primaries and transfer, true 30000/1001 fps, 317 frames. The first 120 complete frames (4.004 s) were decoded into a lossless FFV1 stage with matching SHA-256 frame pixels and exact rational PTS for all 120 frames. Source and stage hashes, exact native witness, commands and frame-level evidence are in the JSON. No metadata was inferred or rewritten beyond the explicitly verified source color fields.

![Actual source frame at 2 seconds](assets/av1-cassiopeia-source.jpg)

## Paired comparison

Reference: x265 fast Q26/LA14, GOP120, 720p Lanczos/HQDN3D, two filter threads, 10-bit. File 296,228 B; video-packet bytes 291,503 B. AV1 P4, 900p, LP1, LA8, H4, Tune1, QP compression strength3, luminance bias10, TF-strength0, one filter thread, 10-bit; varying Q or matched denoise as indicated. All outputs have the original explicit color and exact 120 decoded rational PTS. Compared at the original 1080p display with pinned VMAF v0/v1, SSIM, Y/Cb/Cr PSNR, four 30-frame (1.001 s) windows and full-reference CAMBI respecting the measured encoded geometry.

| Candidate | File savings | Video payload savings | Δ VMAF v0 / v1 | Weak frames | FR CAMBI mean / worst | Decision |
|---|---:|---:|---:|---:|---:|---|
| P4 Q40 · scale only | 11.138% | 10.159% | +4.173 / +3.818 | 0 / 0 | +0.031 / +0.103 | rejected |
| P4 Q39 · scale only | 2.857% | 1.743% | +4.517 / +4.177 | 0 / 0 | +0.036 / +0.110 | rejected |
| P4 Q40 · matched denoise | 14.480% | 13.555% | +3.468 / +3.520 | 0 / 0 | +0.071 / +0.165 | rejected |

![Measured savings and exact one-second FR CAMBI deltas](assets/av1-cassiopeia-banding.svg)

All three candidates saved both physical file and video-packet bytes, increased both mean VMAF scores and all paired spatial metrics in every window, and had zero weak frames. Nevertheless each increased full-reference CAMBI in at least two windows. Lowering Q40 to Q39 did not remove the banding regression; matching the reference denoising at 900p increased it. These are strict rejections, not a quality-preserving production configuration.

The original-frame witness and reference normalized metric bytes were identical across all three trials. Replay of the current strict full-scout decision on each normalized 120-frame pair matched every result exactly. FFmpeg 8.1.3/SVT-AV1 4.3 local two-core lab; elapsed/child peak RSS in the [machine-readable evidence](av1-cassiopeia-fractional-900.json) are not Railway total/cgroup admission proof. Fractional cadence remains offline only; no runtime eligibility, preset, settings, or deployment change.
