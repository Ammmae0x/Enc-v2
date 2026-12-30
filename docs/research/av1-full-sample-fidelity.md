# Optional all-frame AV1 sample fidelity preview

![Measured full-sample fidelity gate and rejected chroma window](../images/av1-full-sample-fidelity.svg)

`/crftest adaptive` remains the fast, report-only rejection scout.
`/crftest adaptive --full` requests a bounded additional all-frame
evaluation, only when the cheap size, speed, cadence, PSNR and
net-cost gates do not already reject the candidate.

The optional paired evaluator uses FFmpeg libvmaf (every frame), floating-point
SSIM and Y/Cb/Cr PSNR against the same filtered pixels. Exactly 4×nominal FPS
ordered frame rows and finite metric values are required. Each corresponding
one-second group's mean delta must be nonnegative for all five metrics,
and no paired frame may lose more than 2 VMAF points. The scout's own
source/reference/candidate timestamp witnesses remain mandatory. Full metric
calls are sequential, bounded by existing memory watching, a 512 MiB
headroom floor, a 25-second per-metric tool timeout, 1 MiB stats cap and
120-second overall optional preview deadline. Missing libvmaf, failed
metrics or resource pressure result in inconclusive, not a fabricated pass.

## Actual local evidence

Two four-second neutral HEVC10 samples from source SHA-256
`07c65da2d635cb7c84dfd2e1b010363ea04b6a1cfb5705ae01175bc0aa5cc98c`,
matched 96 decoded frame timestamps each. The full metric comparisons
took 11.937s and 11.958s, respectively.

| Offset | Worst VMAF Δ | Worst SSIM Δ | Worst PSNR Y/Cb/Cr (dB) | Weak frames | Decision |
| --- | ---: | ---: | --- | ---: | --- |
| 4s | +1.256618 | +0.000313375 | +0.820042 / +0.282012 / +0.082851 | 0/96 | sample pass |
| 37s | +1.139206 | +0.000285625 | +0.650319 / +0.248097 / −0.141003 | 0/96 | reject |

A separate actual whole `--full` preview on the same 45s source
(first offset6s, second22s, original chronological order) measured
44.556s total. First sample passed all five metrics with zero weak
frames, but the next sample AV1 output was larger (690199 vs 664120
bytes); the full preview stayed rejected. Real local media tools and
metrics were run with known fixture metadata and a simulated headroom
preflight, not Railway or user media.

This is **sample evidence only**. Even all sampled windows passing
cannot prove unseen frames are equal in quality, cannot silently apply a
preset, and cannot admit a production codec. The standard fast preview
does not incur this optional additional metric cost.

See also: [preview deadline includes media-slot wait](av1-preview-queue-deadline.md).
