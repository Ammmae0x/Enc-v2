# Pinned SVT-AV1 v4.3.0: relative CAMBI verification and two-source candidate screen

**Status: report only. No production profile or admission changes.** This confirms the relative CAMBI gate on actual FFmpeg outputs, not just fabricated metric rows. Footage is deterministic authored synthetic video, not natural footage or a deployed Railway workload.

![Measured CAMBI traces](av1-pinned-relative-cambi.svg)

## Method

- Dockerfile-pinned FFmpeg `n8.1.3-1018-g945159fc5b-20261130`; release archive SHA-256 exactly `3bd3f0fbc19de29dc1ab395ca8539cd4f202d6a95be6a7ff7a8e2ddb966f92da`. Encoder logs confirmed SVT-AV1 `v4.3.0-152-g5fdf6b2f3`.
- Local Linux process affinity restricted to **two logical CPUs**; child peak RSS via wait4, wall time measured per encode. **Not** a 1 GB cgroup or full-stack Railway validation.
- Three four-second 1920×1080 25 fps H.264 SDR MP4 authored inputs, each exactly 100 frames: radial dusk gradient, moving testsrc2 with mild noise, scrolling testsrc with independent generator/noise seed as holdout. Source declared BT.709/tv, square pixels; independent FFV1 stage framehash and rational PTS proof matched 100/100 per source. First untagged gradient generator was correctly rejected before any qualification; fixed only the generator with explicit setparams and reran.
- Paired reference exact repo `q26-la14`: x265 fast 720p, hqdn3d=1.2:1.2:4:4, pools=2/frame-threads=1/LA14. Candidate SVT P4 900p LP1, existing retention recipe, same frame rate and ten-bit output, no denoiser. Both outputs compared on 1080p decoded original display with VMAF v0+v1, SSIM, Y/Cb/Cr PSNR, FR and relative CAMBI, weak frames, one-second local gates, and file + packet bytes.
- Experimental QM/TF appends `enable-qm=1:qm-min=2:qm-max=15:chroma-qm-min=8:enable-tf=2` to the same candidate recipe. Q34 and Q40.5 variants are **offline experiments**, not recognized production or bot presets. Q40.5 was selected after moving-grid Q40-QM/TF missed size; same fixed Q40.5 tested on separate scrolling-color holdout without retuning. The radial gradient is a negative tuning case; do not infer the new candidate is qualified on dark gradients.

## Full results

| Source / AV1 recipe | File Δ | Video packet Δ | VMAF v0 / v1 Δ | Negative fidelity windows | Raw CAMBI peak Δ | Raw positive windows | Result | Peak RSS MiB | Wall s |
|---|---:|---:|---:|---:|---:|---:|---|---:|---:|
| moving_grid / q40 | +0.12% | +0.48% | +5.548 / +3.973 | 0 | +0.115234 | 0 | REJECT | 386.6 | 38.06 |
| moving_grid / q38.5 | +21.23% | +21.70% | +6.111 / +4.263 | 0 | +0.187057 | 4 | REJECT | 386.5 | 30.44 |
| moving_grid / q40-qmtf | +1.68% | +2.05% | +5.554 / +4.188 | 0 | -0.102304 | 0 | REJECT | 387.1 | 42.80 |
| moving_grid / q40.5-qmtf | -4.76% | -4.43% | +5.109 / +3.912 | 0 | -0.019489 | 0 | PASS sample | 386.7 | 37.17 |
| radial_dusk / q43.75 | -52.30% | -46.97% | -0.095 / +0.052 | 8 | -0.380413 | 0 | REJECT | 369.0 | 11.19 |
| radial_dusk / q40 | -46.87% | -40.07% | -0.159 / +0.357 | 4 | -0.277529 | 0 | REJECT | 369.2 | 9.39 |
| radial_dusk / q38.5 | -45.01% | -37.71% | -0.140 / +0.348 | 4 | -0.196652 | 0 | REJECT | 370.1 | 8.27 |
| radial_dusk / q40-qmtf | -44.96% | -37.64% | -0.009 / +0.352 | 3 | -0.176682 | 0 | REJECT | 369.4 | 9.52 |
| radial_dusk / q34-qmtf | -35.00% | -24.97% | -0.010 / +0.527 | 2 | -0.053585 | 1 | REJECT | 369.5 | 11.08 |
| scrolling_color_holdout / q40 | -42.30% | -38.72% | +3.084 / +2.849 | 0 | -0.072118 | 0 | PASS sample | 377.9 | 9.55 |
| scrolling_color_holdout / q40.5-qmtf | -44.53% | -41.22% | +3.107 / +2.935 | 0 | -0.006129 | 0 | PASS sample | 378.2 | 12.72 |

All 11 evaluations had zero weak VMAF frames and passed the FR CAMBI gate; strict overall result **3 PASS / 8 REJECT**. Full per-frame metrics, byte counts, SHA-256 provenance and exact gate reports are in [the JSON](av1-pinned-relative-cambi.json), replayed by the offline regression test.

## What changed in the experiment

- **Moving grid:** unmodified Q40 improved VMAF +5.548/+3.973 and reduced mean CAMBI, but its predicted peak banding rose 0.511084→0.626318 (+0.115234); FR CAMBI saw a tie. Relative gate correctly rejects. Q40 + QM/TF reduced peak to 0.408780 (−0.102304), but file size grew +1.68%. Q40.5 + QM/TF then passed all gates: 899,472→856,634 bytes (−4.76%); packets 894,979→855,371 (−4.43%); VMAF +5.109/+3.912, no negative local metric windows, raw peak −0.019489. Child peak 395,936 KiB; 37.17 s vs x265 8.352 s (4.45× slower).
- **Independent scrolling color holdout:** fixed Q40.5 + QM/TF passed, 41,657→23,108 bytes (−44.53%), VMAF +3.107/+2.935 and peak −0.006129. Stock Q40 also passed (−42.30%), with a stronger −0.072118 peak reduction and faster 9.549s vs 12.719s. The new variant is not strictly better on every metric even when both pass.
- **Radial dusk:** all five candidates rejected despite savings up to 52.30%. Q40 + QM/TF narrowed the VMAF v0 mean deficit from −0.158665 to −0.009025, but local VMAF/SSIM windows remained negative. Lowering Q to 34 still failed local fidelity and a raw CAMBI window (+0.00584628), even with a lower raw peak and negative mean. More bits alone did not guarantee better banding. Preserve x265 reference here.

**Conclusion:** Q40.5 + QM/TF is a promising source-scoped research hypothesis with 2/2 passes on these authored motion/color clips. The margin on peak banding is small, and lower Q did not fix the radial gradient. Before suggesting a default, require independent natural footage, dense texture/film grain, smooth dark gradient, 50/60fps and HDR tests with qualified models, continuous long clips and the co-resident full bot under the genuine Railway cgroup. No change to active encoder, default retention profile, memory floors or allowed profile list.

## Reproduce

1. From the repository Dockerfile download the exact pinned FFmpeg archive and verify the SHA-256 above. Extract its bin directory.
2. Run `python3 docs/research/research_av1_pinned_relative_cambi.py --ffmpeg-dir /path/to/pinned/bin --output /tmp/enc-pinned-study` (new empty directory, Linux, 2 available logical CPUs). It imports only the pure proof helpers, not the bot runtime. Exact data files include source/stage frame hashes and raw per-model stats; actual wall/RSS vary with host.
3. Replay the checked-in metric rows with `python3 -m pytest -q tests/test_av1_pinned_relative_cambi_report.py`. The test validates strict full-fidelity, FR/relative CAMBI and size decisions from real encoded sample metrics, without running FFmpeg. It does not certify the archive on another machine or reproduce footage.
