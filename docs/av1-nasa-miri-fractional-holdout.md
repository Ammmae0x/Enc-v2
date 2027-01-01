# Real-camera 23.976 fps holdout: size improvement is not a quality pass

**Offline evidence only. No production AV1 admission, recipe, threshold, or deployment change.**

A real source with verified fractional cadence helps test whether the earlier synthetic 24/25/30fps results generalize. They do not yet justify changing the current source gate.

![Actual redacted-free public NASA camera still of the cleanroom installation](assets/av1-nasa-miri-public-still.jpg)

Source: [NASA Goddard — MIRI Instrument Install Time Lapse](https://science.nasa.gov/svs/miri-instrument-install-time-lapse/). Credit: NASA Goddard Space Flight Center; Christopher Gunn (USRA), Michael McClare (HTSI). This is a 480-pixel still from the public camera footage, not an illustration of the weak frame or a metric comparison. The official source is silent; the audio track was measured at −91.0 dB and was not copied into any candidate.

## Exact source and staging

- Official asset SHA-256 `22076f27f148ced666aa74d8a443765302c31bdd28aa0bf517a48cc393ede6e7` (157,573,107 bytes), native H.264 1920×1080 yuv420p, progressive square pixels, BT.709 matrix/transfer/primaries and TV-range explicitly present. Native rational rate **24000/1001**.
- First 96 consecutive source frames (4.004 s), original 1/24000 timebase, no FPS conversion; 24 frames = 1.001 s per local metric window. Preserved PTS exactly in both encoded outputs. Native source/stage raw pixels and clocks proof: `2780f291b49620626161c0b5655a29add3e30c9ce4dac92307de9151af2b15f8`.
- Staging container check: FFV1/NUT lost color metadata on probe; FFV1/MOV retained BT.709 but omitted TV range; **FFV1/MP4** with `-movflags write_colr -video_track_timescale 24000` and the verified source color fields retained all four tags and exact raw pixels/PTS (75,425,103 bytes). The first two stages were excluded, not repaired by guessed metadata.
- Paired same-720p, 10-bit video-only MP4 outputs: actual x265 reference Q26 / LA14 / GOP96 / filter threads 2 / Lanczos + hqdn3d vs memory-bounded SVT-AV1 LP1/LA8/H4/TF0, same GOP and native clocks. The candidate normally uses Lanczos only; Q34 matched-filter trial uses the reference filter chain. Compare display at original 1080p with two VMAF models. All source and stage witnesses, outputs and color tags verified for every completed trial.
- Strict gates: both container and video packet byte totals ≤ reference; nonnegative mean and local metrics, no weak frame (loss >2 VMAF points under either model), and no positive full-reference CAMBI local window. A timeout is inconclusive, not a pass. No gate relaxed.

![Measured comparison of file size and worst local banding signal](assets/av1-nasa-miri-fractional-results.svg)

| Candidate | File bytes from 451,695 | Packet bytes from 447,232 | Δ VMAF V0 / V1 | Weak V0/V1 | Worst local FR CAMBI Δ | Decision |
|---|---:|---:|---:|---:|---:|---|
| P2 Q28 | 709,368 (57.046%) | 708,101 (58.330%) | +7.318 / +7.648 | 0/0 | +0.004107000 | **Reject** |
| P2 Q34 matched | 488,067 (8.052%) | 486,800 (8.847%) | +5.696 / +5.368 | 0/0 | +0.002477333 | **Reject** |
| P2 Q34 | 489,849 (8.447%) | 488,582 (9.246%) | +5.712 / +6.074 | 0/0 | +0.001841833 | **Reject** |
| P2 Q38 | — | — | — | — | — | **Inconclusive** (timeout) |
| P3 Q38 | 374,225 (-17.151%) | 372,958 (-16.607%) | +4.026 / +4.240 | 0/1 | +0.004926292 | **Reject** |

All completed runs had zero negative local VMAF/SSIM/Y/Cb/Cr PSNR metric windows, but all failed the FR CAMBI constraint. P3 Q38 was the only measured candidate smaller on both totals, yet VMAF V1 frame 2 dropped **−3.828395** points, and the FR CAMBI worst group increased **0.004926292**. Reject it despite its 17.15% smaller file and favorable mean scores. No independent holdout tuning is justified from these candidates.

## Resource scope

Two pinned local CPU cores, FFmpeg 8.1.3 / SVT-AV1 4.3, per-encode child-process peak RSS only; this is not the Railway cgroup total or whole-video stability. P3 Q38 used 294,524 KiB and 61.057 s vs x265 379,668 KiB and 19.544 s. P2 Q38 exceeded the 105 s candidate deadline. Keep the established admission floor, safe HEVC fallback, encoder command and current deployment. A different real source is the next useful cross-source test, not more tuning on this rejected window.

[Machine-readable provenance, actual arguments and metric summaries](av1-nasa-miri-fractional-evidence.json) (disposable local paths normalized; no private media). The source itself is not included.
