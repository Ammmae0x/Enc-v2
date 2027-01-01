# Independent Helix Nebula known-color 30 fps holdout

Source: [Observatory Comparison (Hubble/Spitzer/Webb), NASA Science](https://science.nasa.gov/asset/webb/observatory-comparison-hubble-spitzer-webb/); credit NASA, ESA, CSA, STScI, Alyssa Pagan (STScI); acknowledgment NASA/JPL-Caltech, ESO, VISTA, CASU, Joseph Hora (CfA), J. Emerson (ESO). This independent scientific comparison uses actual processed observatory images. The selected source is single-stream, silent, 1920×1080 H.264/yuv420p, progressive, SAR1:1, explicit TV/BT.709 range, matrix, primaries and transfer, exactly 30 fps, 420 frames. The first120 decoded frames (4.000s) have exact native SHA-256 pixel and rational PTS identity with the FFV1 stage; output clocks and color were verified. Source/stage/witness hashes recorded in machine evidence.

![Actual source frame at 2 seconds](assets/av1-helix-source.jpg)

Reference: x265 Q26/LA14 fast, 720p Lanczos+HQDN3D, GOP120, 10-bit, reference 226555 file bytes / 221834 video-packet bytes. AV1 P4 900p LP1/LA8/H4 Tune1/QP compression3/luma bias10/TF0, Lanczos only, 10-bit. The current strict dual VMAF, SSIM, Y/Cb/Cr PSNR, exact local windows and full-reference CAMBI at original display geometry remain unchanged.

| Candidate | File savings | Packet savings | Δ VMAF v0/v1 | Weak frames | FR CAMBI mean/worst | Decision |
|---|---:|---:|---:|---:|---:|---|
| P4 Q40 900p scale-only | 19.904% | 18.805% | +4.957 / +4.501 | 0 / 0 | +0.000468 / +0.001870 | rejected |
| P4 Q39 900p scale-only | 15.374% | 14.178% | +5.365 / +4.800 | 0 / 0 | +0.000367 / +0.001468 | rejected |

![Measured file reduction and banding deltas](assets/av1-helix-banding.svg)

At Q40 the file shrank 19.9% and both VMAF metrics rose, but the last 30-frame window had a small positive FR CAMBI delta of +0.0018705, from exactly one frame (zero-based frame119, +0.056115; all other deltas zero). This is the measured sample edge, not evidence of a whole-video outcome. This is a strict rejection, not a reason to round the metric or weaken the quality gate. Q39 was measured as a single follow-up using the identical source and reference; it still increased FR CAMBI by +0.044025 on frame119 and +0.0014675 on the final 30-frame window. Both remain rejected; do not activate or adjust the zero-band­ing regression gate.

Reference normalized arrays were byte-identical, and the current full-scout decision replay matched both 120-frame results. See [machine-readable evidence](av1-helix-30fps-holdout.json). FFmpeg 8.1.3/SVT 4.3 local two-core lab; elapsed and child RSS are local only. No runtime, gate, preset, queue or deployment changes.
