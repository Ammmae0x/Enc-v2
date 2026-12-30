# Measured P8 proposal for long, verified 30fps portrait full previews

![Measured actual full-preview windows](av1-long-portrait-p8-preview.svg)

## Scope

The report-only adaptive AV1 preview now proposes **SVT P8, CRF38.25, Tune4, explicit QPC strength 0** instead of P9 CRF38 only when the user requests `full=True`, the validated visual span is at least 600 seconds, and the existing exact verified lossless-stage eligibility survives the origin check: 1080×1920 H.264 8-bit, square pixels, progressive, limited range, left chroma, one non-attached primary stream, exact integer 30/1 raw and normalized rates, no unmeasured color/HDR/rotation metadata, and zero video/container origin. Short, quick, fractional, 25fps, unverified portrait and all other proposals retain their previous behavior. No production encoder default, settings, admission, automatic switch, queue or deployment changes. The full preview still reports sample evidence only; it does not enable a codec.

## Why this scope

Earlier full 60s synthetic encoding research established P8/Q38.25 joint quality, size and speed wins on motion and mixed contrast/noise. A third distinct source had better quality but larger AV1 output and was correctly disqualified by the full-source size comparison. That is why source-specific testing is mandatory. The actual 180s/60s previews with a P8 experimental override all rejected appropriately:

| Fixture | Actual P8 preview gate | Measured detail |
|---|---|---|
| motion, 180s | `probe_overhead` | Last window 176,196→147,774 bytes; projected net -1.700s |
| mixed, 180s | `sample_size` | Last window 151,830→162,399 bytes |
| distinct, 60s | `probe_overhead` | Last window 29,719→28,371 bytes; projected net -2.962s |

## Actual 600-second full-preview evidence

Local pinned FFmpeg 8.1.3 / SVT-AV1 4.3.0, two-CPU affinity; actual low-memory governor and verified lossless stage under modeled 1 GiB headroom. Both neutral 600s sources use `testsrc2=s=1080x1920:r=30`, `setsar=1`, H.264 ultrafast CRF20, GOP120, 2 threads. The independent mixed source includes `eq=contrast=0.62:brightness=-0.06:enable='between(t,150,420)',noise=alls=4:allf=t+u:all_seed=27189`. The test called the actual full preview entrypoint with the prior proposal and with an override of the measured candidate fields only. Each candidate used the exact same source and four-second extraction/filter, x265 CRF26 reference, packet-prioritized sample offsets, stage SHA/PTS/SAR verification, size and speed gate, shared PSNR, full five-metric/weak-frame gate, and conservative elapsed-probe accounting. No real user media was accessed.

| Source | Existing P9 verdict | P8 full-sample verdict | Preview elapsed | Conservative projected net |
|---|---|---|---:|---:|
| motion | `sample_size`: 161,173→168,853 B | `full_sample_evidence`; 3/3 full pass, no weak | 31.528s | +6.135s |
| mixed | `sample_size`: 139,787→157,933 B | `full_sample_evidence`; 3/3 full pass, no weak | 32.167s | +14.776s |

### Actual sampled output bytes and per-window encode times

| Source | Offset | x265 B | AV1 B | x265 s | AV1 s | Full fidelity |
|---|---:|---:|---:|---:|---:|---|
| motion | 300 | 161,173 | 137,824 | 1.973 | 1.722 | **PASS**, weak 0 |
| motion | 90 | 171,123 | 153,353 | 2.022 | 1.580 | **PASS**, weak 0 |
| motion | 510 | 171,051 | 148,611 | 2.031 | 1.558 | **PASS**, weak 0 |
| mixed | 300 | 139,787 | 139,159 | 1.965 | 1.559 | **PASS**, weak 0 |
| mixed | 90 | 172,739 | 154,721 | 1.985 | 1.644 | **PASS**, weak 0 |
| mixed | 510 | 172,398 | 154,207 | 2.034 | 1.722 | **PASS**, weak 0 |

Worst 1-second candidate-minus-reference metric mean in each sampled window (strict ≥0):

| Source | Offset | VMAF | SSIM | PSNR Y | PSNR Cb | PSNR Cr |
|---|---:|---:|---:|---:|---:|---:|
| motion | 300 | +1.688342 | +0.000687 | +1.588907 | +1.943968 | +0.741980 |
| motion | 90 | +2.008545 | +0.000689 | +1.608177 | +1.131730 | +0.855443 |
| motion | 510 | +1.534571 | +0.000781 | +1.659046 | +1.984072 | +0.896172 |
| mixed | 300 | +1.974208 | +0.000759 | +2.462782 | +1.535128 | +0.680524 |
| mixed | 90 | +1.846475 | +0.000647 | +1.639416 | +1.306152 | +0.765892 |
| mixed | 510 | +1.286438 | +0.000845 | +1.816866 | +1.996000 | +0.973284 |

Each sample has 120 exact aligned decoded PTS and the verified stage requires exact source/decoded raw SHA-256 pixel hashes and 406×720/SAR405:406 geometry (9:16). Three four-second windows represent only 12 seconds of each 600-second source. The projection uses the **slowest observed per-window time saving / 4 × validated visual span − measured total probe wall time**, not an actual full-video encoding time. Positive projection is not a guarantee. The sample evidence does not establish full-video fidelity or authorize a production codec.

## Regression tests

The pure proposal selection and actual entrypoint test cover full vs quick, 600-second inclusive boundary vs shorter, invalid duration, legacy/unverified stage, fractional and integer25, landscape vs portrait, exact AV1 argv, and actual visual span (not raw duration). Nonzero/missing origin retains the prior proposal before any stage. Fault injection before encoder launch proves the report selects the expected recipe and cleans the scratch directory. The unchanged preview gates remain authoritative.
