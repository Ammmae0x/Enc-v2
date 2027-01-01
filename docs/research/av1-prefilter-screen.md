# Matched-resolution AV1 prefilter screening (local exploratory)

**Report only.** This is not a pinned-build qualification or a production preset. It explores a specific question raised by the real-footage research: does applying the same denoiser to AV1 automatically improve its compression or quality? The local FFmpeg 7.1.6 build has no libvmaf/CAMBI. PSNR and SSIM are screening metrics, not replacements for the production research gate.

## Method

Two deterministic authored 1280×720 sequences, 25 fps, 4 s / 100 frames each: moving noisy test pattern and dim moving gradient. Both are 8-bit-origin synthetic material converted to 10-bit encoding inputs (not native 10-bit camera footage). The x265 reference uses the observed CRF26/fast/LA14/pools2 and `hqdn3d=1.2:1.2:4:4`. The candidate uses local SVT-AV1 P6/LP1 at Q40 with and without the same filter, and Q36 with the filter. All outputs have the same geometry and sorted packet PTS as the paired reference. Per-frame luma PSNR and SSIM are measured against the **unfiltered** original; 25-frame sums compare four one-second windows. File and video packet sizes are both recorded. No audio and no external samples. This does not measure memory: no process/cgroup RSS or long-video validation was performed.

Binary hashes and exact run outputs: [av1-prefilter-screen.json](av1-prefilter-screen.json). Reproduction: `python3 docs/research/research_av1_prefilter_screen.py` with the stated local build (scripts create and remove temporary data).

![Controlled screening result](av1-prefilter-screen.svg)

| Source | Candidate | File Δ | Y PSNR Δ | SSIM Δ | Negative Y / SSIM windows |
| --- | --- | ---: | ---: | ---: | ---: |
| Motion/noise | Q40 raw | −35.30% | +0.3341 dB | +0.001490 | 0 / 0 |
| Motion/noise | Q40 same denoise | −34.96% | +0.3358 dB | +0.001461 | 0 / 0 |
| Motion/noise | Q36 same denoise | −11.44% | +1.2651 dB | +0.002780 | 0 / 0 |
| Dark gradient | Q40 raw | −54.35% | −0.1128 dB | +0.000022 | 4 / 1 |
| Dark gradient | Q40 same denoise | −55.05% | −0.3955 dB | −0.000015 | 4 / 3 |
| Dark gradient | Q36 same denoise | −22.06% | −0.0825 dB | +0.000011 | 4 / 2 |

## Decision

The matched filter was **not** an automatic win: at Q40 the motion sample's raw AV1 output was 0.51% smaller than its filtered counterpart; quality proxy deltas were almost unchanged. On the dim gradient, using the filter made the mean luma loss larger (−0.3955 dB) despite saving another 147 bytes. Lowering CRF to 36 still produced four negative luma windows. All gradient candidates are rejected by this screening rule. Motion candidates are hypotheses for a pinned, strictly scored natural-footage trial, **not qualified quality passes**. This experiment does not alter preset, retention profile, or admission guards. Future work should compare matched-resolution and matched-filter candidates at equal bytes, use the pinned encoder and dual VMAF/FR CAMBI gates, and test natural independent holdouts under the 1 GB co-resident budget.
