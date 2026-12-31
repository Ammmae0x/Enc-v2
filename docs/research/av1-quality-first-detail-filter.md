# Quality-first native detail preservation: scale-only end-to-end comparison

![Measured candidate quality and compression](av1-quality-first-detail-filter.svg)

![Actual decoded neutral frame and identical enlarged crops](av1-quality-first-detail-filter-actual-crops.svg)

**Research only.** In earlier codec-only comparisons the reference retained the production denoise filter. This time the target is the original *decoded* source scaled to 1280×720 with Lanczos, without denoising; quality therefore includes preprocessing loss. Source is an independently generated neutral 1080p30 detail/motion/grid/text pattern, 24 seconds, H.264 CRF18, no user video. All seven outputs had exact 720 decoded PTS and geometry. The crop sheet uses actual frame #360 at 12s, same integer crop coordinates, nearest-neighbour magnification. No speed gate; no larger bytes and full local quality preservation remain mandatory. 1/10 strict quality-size comparisons passed. A local pass is not authorization to apply a live preset.

| Candidate | Filter | Seconds | Video-only bytes | Peak FFmpeg KiB | Mean VMAF | Mean Float SSIM | PSNR Y/Cb/Cr |
|---|---|---:|---:|---:|---:|---:|---|
| x265-Q26-standard | standard | 41.376 | 3,618,055 | 387,656 | 94.2896 | 0.995655 | 41.025/40.117/38.839 |
| x265-Q28-standard | standard | 35.460 | 2,591,721 | 369,768 | 93.1081 | 0.994076 | 39.913/39.008/37.686 |
| x265-Q26-off | scale only | 35.177 | 3,670,532 | 382,860 | 94.5403 | 0.995885 | 41.126/40.195/38.927 |
| AV1-P5-Q34-T1-QPC3-standard | standard | 51.576 | 3,706,478 | 339,268 | 96.3787 | 0.997042 | 43.231/41.995/40.601 |
| AV1-P5-Q34-T1-QPC3-mild | mild | 51.393 | 3,733,158 | 339,652 | 96.4668 | 0.997112 | 43.308/42.049/40.647 |
| AV1-P5-Q34-T1-QPC3-off | scale only | 48.962 | 3,736,608 | 336,644 | 96.5426 | 0.997155 | 43.342/42.059/40.654 |
| AOM-CPU6-Q30-standard | standard | 176.488 | 1,552,540 | 283,468 | 94.5549 | 0.996734 | 41.241/40.532/38.603 |

## Compared with x265-Q26-standard

| Candidate | Size Δ | Time improvement (not gate) | Mean VMAF Δ | Worst 1s VMAF Δ | >2 VMAF loss frames | Neg. windows V/S/Y/Cb/Cr | Gate |
|---|---:|---:|---:|---:|---:|---|---|
| x265-Q26-off | +1.45% | +14.98% | +0.2507 | +0.0634 | 0 | 0/0/0/0/0 | REJECT |
| AV1-P5-Q34-T1-QPC3-standard | +2.44% | -24.65% | +2.0891 | +1.9262 | 0 | 0/0/0/0/0 | REJECT |
| AV1-P5-Q34-T1-QPC3-mild | +3.18% | -24.21% | +2.1772 | +1.9215 | 0 | 0/0/0/0/0 | REJECT |
| AV1-P5-Q34-T1-QPC3-off | +3.28% | -18.33% | +2.2530 | +2.0588 | 0 | 0/0/0/0/0 | REJECT |
| AOM-CPU6-Q30-standard | -57.09% | -326.55% | +0.2653 | -0.1734 | 3 | 7/0/1/0/23 | REJECT |

## Compared with x265-Q28-standard

| Candidate | Size Δ | Time improvement (not gate) | Mean VMAF Δ | Worst 1s VMAF Δ | >2 VMAF loss frames | Neg. windows V/S/Y/Cb/Cr | Gate |
|---|---:|---:|---:|---:|---:|---|---|
| x265-Q26-off | +41.63% | +0.80% | +1.4322 | +1.1623 | 0 | 0/0/0/0/0 | REJECT |
| AV1-P5-Q34-T1-QPC3-standard | +43.01% | -45.45% | +3.2706 | +3.0094 | 0 | 0/0/0/0/0 | REJECT |
| AV1-P5-Q34-T1-QPC3-mild | +44.04% | -44.93% | +3.3587 | +3.0781 | 0 | 0/0/0/0/0 | REJECT |
| AV1-P5-Q34-T1-QPC3-off | +44.17% | -38.08% | +3.4345 | +3.1480 | 0 | 0/0/0/0/0 | REJECT |
| AOM-CPU6-Q30-standard | -40.10% | -397.71% | +1.4468 | +0.9750 | 0 | 0/0/0/0/0 | PASS |

All objective values are computed on unedited decoded frames, not the screenshots. Actual reference Q26 LA14 FT2, Q28 LA12 FT1, fast, pools2 and GOP120. AV1 bounded SVT P5 T1 QPC3, LP1 LA8 H4 with standard/mild/no denoise; libaom CPU6 Q30 good usage/2 threads/lag8/row-mt=1, SSIM tune. Raw rows include exact settings and source hash. Maintain current production fallback; separate independent holdouts and headroom checks required for any candidate.

[Measured rows](av1-quality-first-detail-filter.jsonl).

**Key result:** libaom CPU6 Q30 vs effective Q28: −40.10% bytes, +1.4468 mean VMAF, +1.3276 dB Y-PSNR, zero negative 1-second windows and zero weak frames, exact 720 PTS; peak process 283,468 KiB vs 369,768 KiB (−23.34%). Encode 176.488s vs 35.460s (4.98× slower). Against Q26 it was 57.09% smaller but had 3 weak frames and 31 negative metric windows, so it is **rejected** for Q26. SVT P5Q34 off/mild/standard all had positive quality deltas but exceeded Q26 size. No runtime or production change.

**Railway applicability guard:** current main’s <1 GiB governor in `bot/workers/encoders/encode_cmd.py` forces `row-mt=0` for libaom and caps lag at 8. This offline candidate used explicit `row-mt=1`; production-equivalent row-mt=0 must be separately encoded and checked for size, all paired metrics, PTS and memory before even considering a runtime preview or preset. The results above are valid only for the tested command.
