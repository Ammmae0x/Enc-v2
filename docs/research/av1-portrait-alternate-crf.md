# Portrait P8: source-dependent CRF convergence

![Measured size and speed frontier](av1-portrait-alternate-crf.svg)

## Scope

Independent 60-second neutral 1080×1920 H.2648 integer30 source (not the motion or mixed `testsrc2` fixtures). Pinned FFmpeg 8.1.3 / SVT-AV1 4.3.0 with two-CPU affinity; actual low-memory governor, P8/T4/LP1/H4/LA8/QPC0 and filter_threads=1. The x265 baseline matches the effective CRF26 and existing 720p scale/denoise, same GOP and video stream. All reference outputs are 381,452 bytes with identical video packet signature. Each timed group uses its own x265 execution to avoid cherry-picking wall time. No audio; local per-process RSS, not Railway container memory.

Source: `testsrc=s=1080x1920:r=30:d=60`; `eq=contrast=0.81:brightness=-0.03:enable='between(t,20,40)',noise=alls=5:allf=t+u:all_seed=45271,setsar=1`, encoded H.264 ultrafast CRF20, GOP120, two threads, yuv420p. The source was regenerated from the same recipe in each group; container SHA-256 values differ:

- CRF38/38.25 group: `e9d77dc02789ddd7085c95a2e1467403d07d8b67601254552c9ad097091d507f`
- CRF39/39.5/40 group: `6dddf873468622ae21384eda8c4d3382963d4002f558820ba63ef0c9e65c3975`
- CRF40.5/41/42 group: `787ab7ea3aaac0caaefe40a3b77f000a0378738593bd79242a475b7206f24d8e`

All three x265 reference video packet fingerprints match exactly (`cd5d2bea459dff5345cb8812cd7a3301a2bb2f7037c81a5180fb42bafc588cf4`, 1,800 packets), with the same output size and decoded PTS; no claim of bit-identical source containers. Each candidate must match all 1,800 normalized decoded PTS; full per-frame VMAF + float SSIM + PSNR Y/Cb/Cr, no frame with VMAF delta <−2, no negative 1-second metric average, no larger output, faster encoding.

## Full-file evidence

| CRF | x265 time | AV1 time | x265 RSS (KiB) | AV1 RSS (KiB) | AV1 B | Size Δ | Speed gain | Weak frames | Verdict |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|
| 38 | 27.058s | 35.694s | 217,272 | 170,912 | 418,724 | +9.77% | -31.92% | 0 | size + speed |
| 38.25 | 27.058s | 22.028s | 217,272 | 172,772 | 416,137 | +9.09% | +18.59% | 0 | size |
| 39 | 25.799s | 20.251s | 216,684 | 171,168 | 405,989 | +6.43% | +21.50% | 0 | size |
| 39.5 | 25.799s | 19.966s | 216,684 | 171,680 | 401,147 | +5.16% | +22.61% | 0 | size |
| 40 | 25.799s | 19.984s | 216,684 | 171,484 | 388,396 | +1.82% | +22.54% | 0 | size |
| 40.5 | 25.203s | 20.196s | 217,836 | 171,148 | 384,085 | +0.69% | +19.87% | 0 | size |
| 41 | 25.203s | 20.681s | 217,836 | 172,340 | 377,744 | -0.97% | +17.94% | 0 | PASS |
| 42 | 25.203s | 20.172s | 217,836 | 171,508 | 369,968 | -3.01% | +19.96% | 0 | PASS |

Worst candidate-minus-reference one-second average (all 60 windows and all five metrics nonnegative):

| CRF | VMAF | SSIM | PSNR Y | PSNR Cb | PSNR Cr |
|---:|---:|---:|---:|---:|---:|
| 38 | +0.273570 | +0.000258 | +5.145420 | +5.682732 | +5.546995 |
| 38.25 | +0.210284 | +0.000266 | +5.106754 | +5.624061 | +5.478232 |
| 39 | +0.219013 | +0.000252 | +4.874323 | +5.431099 | +5.310327 |
| 39.5 | +0.194757 | +0.000259 | +4.481637 | +5.150217 | +4.970338 |
| 40 | +0.168451 | +0.000230 | +4.477825 | +5.124890 | +4.879861 |
| 40.5 | +0.188529 | +0.000243 | +4.314659 | +4.908295 | +4.698098 |
| 41 | +0.173833 | +0.000224 | +4.184230 | +4.610701 | +4.523606 |
| 42 | +0.119165 | +0.000232 | +3.859930 | +4.421082 | +4.150734 |

CRF41 and CRF42 clear the full-file size/speed/fidelity criteria on this one exact source. CRF38.25 was not a valid full-file choice here (+9.09% size), despite the same input codec/shape/cadence as earlier positive fixtures. Higher CRF is not a universal fix: the earlier mixed-source higher-CRF candidates had negative Cr fidelity windows. No candidate is generalized or admitted to production.

## Real selector recheck: charge the whole probe

The merged #1013 selector was also exercised on the 600s motion fixture with no candidate override. The first two sampled windows had smaller AV1 bytes, 0 weak frames and all five full quality metrics nonnegative. However, the conservative projected net benefit became **−2.787s** after **20.768s** of actual probe time. It stopped before the third window with `probe_overhead`, correctly rejecting the candidate rather than assuming earlier successful timings would repeat. This complements the two prior positive preview repetitions in [the original report](av1-long-portrait-p8-preview.md); the result varies with measured timing and the gate remains required.

No new runtime thresholds, codec defaults, or automatic admission changes.

## Exact-output parallelism checks: keep current low-memory bounds

A separate identity matrix used the existing glibc allocator controls, two-CPU affinity, original neutral 60s motion and mixed sources, and P8/Q38.25/T4/QPC0. Within each matrix and source, every trial had identical output bytes, video packet fingerprint, codec stream signature, and decoded pixels/PTS. LP2 and FT2 were explicit local lab overrides after the real governor; no production changes.

| Experiment | Source | Variant | Wall s | Peak process KiB | CPU s |
|---|---|---|---:|---:|---:|
| LP2 | motion | LP1 | 30.862 | 157,256 | 37.962 |
| LP2 | motion | LP2 | 30.164 | 181,140 | 48.763 |
| LP2 | motion | LP2 | 29.963 | 181,328 | 48.655 |
| LP2 | motion | LP1 | 30.317 | 156,940 | 37.592 |
| LP2 | mixed | LP1 | 30.327 | 156,032 | 37.595 |
| LP2 | mixed | LP2 | 29.997 | 182,452 | 48.675 |
| FT2 | motion | FT1 | 30.210 | 156,596 | 37.472 |
| FT2 | motion | FT2 | 31.290 | 159,008 | 38.647 |
| FT2 | motion | FT2 | 30.488 | 157,340 | 38.127 |
| FT2 | motion | FT1 | 31.649 | 157,200 | 39.034 |
| FT2 | mixed | FT1 | 30.614 | 156,088 | 37.994 |
| FT2 | mixed | FT2 | 31.221 | 157,148 | 39.063 |

LP2 reduced median motion wall time by ~1.72%, and mixed wall time by ~1.09%, but increased process peak by ~15–17% and CPU time by ~29%. FT2 had practically unchanged motion median wall time (30.930s → 30.889s) and slowed the mixed fixture (30.614s → 31.221s). Neither demonstrates a robust speed improvement worth spending more headroom; keep LP1/FT1.

All data here are local synthetic benchmarks, not production or global cohort claims.
