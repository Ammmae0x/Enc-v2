# Native 480p quality-first: original-scale full-reference banding guard

![Measured five-metric parity and additional metric cost](av1-native480-original-scale-band-guard.svg)

![Actual neutral decoded crops](av1-native480-original-scale-band-guard-actual-crops.svg)

The [Netflix CAMBI documentation](https://github.com/Netflix/vmaf/blob/master/resource/doc/cambi.md) describes optional full-reference banding evidence, distinct from the no-reference score. The native HEVC8 480p quality-first preview already measures the decoded original-scale target after the common-filter comparison. Preserve that existing gate and add full-reference CAMBI only there, not to normal, filtered, direct, or production codec selection paths. Missing or mismatched source-band witnesses and non-finite or negative banding metrics fail closed. Non-positive full-reference mean and worst one-second deltas are required; no-reference mean is diagnostic only.

Prior [720p dark-gradient research](./av1-quality-first-p4-low-light-mild-frontier.md) established concrete cases where the five-metric and byte gates passed yet full-reference banding increased. P4 Q27 and Q28 mild had respectively +0.001547/+0.000922 mean CAMBI and +0.028044/+0.020025 worst-one-second delta, with zero weak frames and zero negative five-metric blocks. That is separate 720p evidence, not general validation of a native480 recipe.

## Actual native480 metric cost and parity

Two neutral deterministic 4s 854×480p24 HEVC8 sources (motion grid/noise and low-light radial gradient) and actual x265 Q26 / AV1 P5 Q34 outputs, both using the established scale/denoise chain. The old and new repository command builders run on the same files with exact normalized decoded PTS. All 384 five-metric frame rows and pooled means match exactly; the only extra feature is full-reference CAMBI. Pinned local FFmpeg 8.1.3, serial processes, not Railway total memory.

| Fixture | Encode | Before metric s | CAMBI metric s | Before peak KiB | CAMBI peak KiB | Five-metric SHA-256 parity | Full-ref CAMBI mean |
|---|---|---:|---:|---:|---:|---|---:|
| motion | x265-Q26 | 6.080 | 7.202 | 131,804 | 138,800 | exact | 0.000000 |
| motion | P5-Q34-AV1 | 5.846 | 7.801 | 133,000 | 144,640 | exact | 0.000000 |
| gradient | x265-Q26 | 5.261 | 7.177 | 128,296 | 137,884 | exact | 0.000000 |
| gradient | P5-Q34-AV1 | 5.137 | 7.131 | 131,500 | 140,464 | exact | 0.000000 |

| Fixture | AV1 byte Δ | Old five-metric gate | New original-scale gate | Full-ref CAMBI mean Δ | Worst second Δ |
|---|---:|---|---|---:|---:|
| motion | +1.807% | full_sample_passed | full_sample_passed | +0.000000 | +0.000000 |
| gradient | -49.085% | rejected | rejected | +0.000000 | +0.000000 |

No-reference banding differences are diagnostic only. The new optional rejection is not a production admission rule or proof of banding safety for all content. Existing deadline, headroom, original source identity, frame cadence, size and five-metric gates remain unchanged. Resource limits may safely make a preview inconclusive. [Exact raw data and decisions](av1-native480-original-scale-band-guard.json).

## Measured cost and scope

The additional feature increased local per-metric wall time by 1.122–1.994 seconds and peak RSS by 6,996–11,640 KiB. The largest measured enhanced metric process was 144,640 KiB and 7.801s. These are individual-process measurements, not proof the full preview fits its budget under Railway load; all existing memory gates and overall/per-command deadlines remain unchanged. The 480p motion sample passed both fidelity comparators but failed byte size (+1.807%); the gradient failed both fidelity comparators despite smaller output. No additional 480p banding loss was present on these two fixtures; the previously measured 720p false-passing examples motivate a conservative guard rather than a claimed native480 visual improvement.

Local direct controls covered exact three banding decisions, unchanged normal mode, ten malformed/mismatched witnesses, both graph modes, and seven isolated actual quality-window scope/failure cases. Added hosted regression cases cover graph isolation, invalid/missing/source mismatched feature evidence, banding-only rejection, and report formatting. Local pytest unavailable.
