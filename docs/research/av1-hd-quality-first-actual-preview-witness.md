# Actual HD quality-first preview witness

![Measured source-window results](av1-hd-quality-first-actual-preview-witness.svg)

![Exact original and filtered reference proof](av1-hd-quality-first-actual-preview-witness-proof.svg)

The HD 1080p landscape H.264 trial preserves a scale-only original stage while proving the actual x265 common-filter encoder input, using an independent filtered framehash from the original decode and inline x265 input hash. All 120 original stage and reference-input hashes and matching PTS must agree. AV1 uses the verified scale-only original stage. The local paired PSNR scout is followed by independently evaluated full V0 common-filter and original-scale fidelity (plus full-reference CAMBI); no weak/negative local block, added banding or larger sample can qualify.

The research-only draft input qualification is exact progressive 1920×1080 H.264 8-bit SDR limited-range left-chroma square-pixel integer-30, zero origin, absent explicit matrix/transfer/primaries, duration ≥24s, fixed x265 Q26. Other sources would continue the previous route. Both actual candidates rejected, so this is evidence only; the tentative runtime code stays unmerged. These are controlled local full-three-window previews, not full-video encoding or production admission. Memory/semaphore/profile adapters are local; actual FFmpeg commands, source/stage witnesses, code gate and deadline run.

| Source | Candidate | Actual wall | Passed windows | Decision |
|---|---|---:|---:|---|
| pan | P4/Q34 | 156.830s | 2/3 | local_original_banding |
| grid | P3/Q34 | 110.595s | 1/3 | local_original_banding |

| Source | Offset | Reference bytes | AV1 bytes | Size Δ | Original VMAF Δ | Original FR CAMBI mean/worst Δ | Full status |
|---|---:|---:|---:|---:|---:|---|---|
| pan | 3 | 920,313 | 868,686 | -5.610% | +2.83490 | +0.00000000/+0.00000000 | full_sample_passed |
| pan | 12 | 778,429 | 753,043 | -3.261% | +2.80071 | +0.00000000/+0.00000000 | full_sample_passed |
| pan | 20 | 928,637 | 879,153 | -5.329% | +2.91145 | +0.00084172/+0.00247600 | rejected |
| grid | 3 | 642,399 | 584,276 | -9.048% | +2.57860 | +0.00000000/+0.00000000 | full_sample_passed |
| grid | 12 | 587,106 | 556,640 | -5.189% | +2.35729 | +0.00000195/+0.00000780 | rejected |

Pan measured sample total 2,627,379→2,500,882 bytes (-4.815%), 2/3 complete strict passes. Local child encode peak 387.0 MiB x265 versus 285.2 MiB AV1.

Grid measured sample total 1,229,505→1,140,916 bytes (-7.205%), 1/3 complete strict passes. Local child encode peak 386.2 MiB x265 versus 283.3 MiB AV1.

Previous [independent dual-model and crop evidence](av1-hd-quality-first-preset-banding-tradeoffs.md) includes all tested P3/P4/fractional CRFs and TF0. No tolerance or production activation. [Raw local preview traces](av1-hd-quality-first-actual-preview-witness.json).
