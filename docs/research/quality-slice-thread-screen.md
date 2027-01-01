# UHD H.264 slice-thread quality probe follow-up

[Prior screen](quality-decode-thread-screen.md) found that two default source decoder threads reduced sample elapsed by 22.96%, but increased the observed maximum FFmpeg child RSS by 40.66 MiB. This follow-up asks whether **slice-only** parallelism can avoid the extra frame-thread buffers.

## Scope and method

Same local FFmpeg 7.1.6 (not production's pinned build), two-core process affinity, neutral generated 3840×2160 60 fps H.264 testsrc2, 6 s. Generate independent encodes with x264 `slices=1` and `slices=4` requested. The latter is specifically an artificial slice-parallel fixture, not a sample of a real upload. Output is independently generated 720p H.264. Same production-shaped metric graph, 5 s at 0.5 s, 12 fps, 480×270, no audio; output decoder and both filter thread limits remain one. Compare source `-threads 1`, default `-threads 2`, and `-threads 2 -thread_type slice`. No encoder or metric setting is changed in production.

## Timing screen (four-slice fixture)

| Mode | Elapsed s, runs | Mean s | Highest observed FFmpeg child RSS KiB | SSIM | PSNR |
|---|---|---:|---:|---:|---:|
| One thread | 5.1229, 6.0342 | 5.57855 | 121900 | 0.996643 | 49.336672 |
| Two default threads, single timing | 4.1161 | 4.1161 | 160556 | 0.996643 | 49.336672 |
| Two slice-only threads | 3.6396, 4.4760 | 4.0578 | 123688 | 0.996643 | 49.336672 |

The two-slice-only timing mean declined by 27.26%; highest observed child RSS increased only 1.746 MiB versus the one-thread timings. The default two-thread sample had much higher RSS. Do not interpret one default-thread timing as a stable mean.

## Regenerated single/four-slice metric-stat replay

One run per setting with stats files enabled. Both SSIM and PSNR raw 60-row text outputs are byte-identical within each source:

| Fixture | One thread elapsed/RSS | Two slice-only threads elapsed/RSS | Elapsed change |
|---|---|---|---:|
| 1 slice requested | 5.8605 s / 123296 KiB | 5.8288 s / 121908 KiB | -0.54% |
| 4 slices requested | 5.6660 s / 122048 KiB | 4.6097 s / 121000 KiB | -18.64% |

Single-slice replay: SSIM `04f8df917463f1d6fde8f38404b403ca7eeb2a3bea5e055ee3dbc0f62b29fc0b`, PSNR `d98e142e17496717bb246eda21d8428efb34ab89721357dae90da50878a40210`. Four-slice replay: SSIM `450d3510f2aabd5b925d941c6ade6fc8c596d4a4ae41e3c09d041fee82e2306a`, PSNR `f68624bd31159987e61f6c0674aa48989710604191a8b73e93461bd8b3b0c87b`.

![Slice-only quality probe timing illustration](quality-slice-thread-screen.svg)

## Decision

Promising for multi-slice UHD H.264 sources; the one-slice fixture had no meaningful speed benefit. This is not proof of safety on HEVC/AV1, not an encode-speed result, and not a full-stack Railway cgroup measurement. No default is changed. Next: pinned version, varied real legally authorized H.264 sources and 1 GB full-stack validation including CPU quota, decode errors/cadence and signed-off memory gates. Do not assume that arbitrary H.264 files are multi-slice or that any benefit extrapolates to AV1.

## Reproduce

Use the [prior screen's commands](quality-decode-thread-screen.md#reproduce) with source duration 6 s, add `-x264-params slices=1` or `slices=4` to generation and set paired seeks to 0.5 s. For the slice-only candidate, place `-threads 2 -thread_type slice` before the first input; retain one output-input thread and one filter thread. Run four-slice baseline and slice-only twice interleaved plus one default-two-thread timing, and independently repeat stats-file mode for each fixture/thread option. Remove synthetic temp files afterward.
