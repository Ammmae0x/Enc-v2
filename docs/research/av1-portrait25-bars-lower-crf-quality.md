# AV1 portrait bars: lower-CRF quality refinement

![Measured comparison, including local VMAF losses](av1-portrait25-bars-lower-crf-quality.svg)

**Research only.** Follow-up to [the independent 25fps holdout](av1-25fps-strict-fine-holdouts.md). Reuse the identical independent-bars synthetic source (source SHA-256 `fb964a8dba9baa4f294930ad5784a5a1e53f06408eb6c8117b4779a4d09bf37a`), so this is exploration, not fresh independent evidence. The earlier P8/Q43 and Q46 candidates were small and fast but failed local VMAF. Test lower CRF38/40/42 at P8 and CRF38/40 at P7, tune4 QPC0, LP1/H4/LA8/filter_threads1. All ten strict candidate-reference comparisons reject, even though time and size improve. In particular, P7/Q40 leaves four negative VMAF windows even against CRF28, with worst −0.054 points; the gate must not be relaxed simply because the difference is small.

## x265-Q26 reference

16.901s, 164,140 B, peak 201,188 KiB.

| Candidate | Seconds | Bytes | Peak KiB | Faster | Size Δ | Weak | Neg. windows V/S/Y/Cb/Cr | Worst local VMAF Δ | Gate |
|---|---:|---:|---:|---:|---:|---:|---|---:|---|
| P8-Q38-T4-QPC0-bounded | 11.488 | 87,417 | 157,716 | +32.03% | -46.74% | 0 | 16/0/0/0/0 | -0.436787 | REJECT |
| P8-Q40-T4-QPC0-bounded | 11.373 | 82,633 | 156,956 | +32.71% | -49.66% | 0 | 16/0/0/0/0 | -0.463412 | REJECT |
| P8-Q42-T4-QPC0-bounded | 11.439 | 80,026 | 162,588 | +32.32% | -51.25% | 0 | 13/0/0/0/0 | -0.433201 | REJECT |
| P7-Q38-T4-QPC0-bounded | 14.293 | 89,401 | 160,196 | +15.43% | -45.53% | 0 | 17/0/0/0/0 | -0.400483 | REJECT |
| P7-Q40-T4-QPC0-bounded | 13.671 | 83,700 | 160,668 | +19.11% | -49.01% | 0 | 8/0/0/0/0 | -0.426370 | REJECT |

## x265-Q28 reference

16.442s, 150,686 B, peak 193,472 KiB.

| Candidate | Seconds | Bytes | Peak KiB | Faster | Size Δ | Weak | Neg. windows V/S/Y/Cb/Cr | Worst local VMAF Δ | Gate |
|---|---:|---:|---:|---:|---:|---:|---|---:|---|
| P8-Q38-T4-QPC0-bounded | 11.488 | 87,417 | 157,716 | +30.13% | -41.99% | 0 | 4/0/0/0/0 | -0.173530 | REJECT |
| P8-Q40-T4-QPC0-bounded | 11.373 | 82,633 | 156,956 | +30.83% | -45.16% | 0 | 4/0/0/0/0 | -0.235188 | REJECT |
| P8-Q42-T4-QPC0-bounded | 11.439 | 80,026 | 162,588 | +30.43% | -46.89% | 0 | 4/0/0/0/0 | -0.150654 | REJECT |
| P7-Q38-T4-QPC0-bounded | 14.293 | 89,401 | 160,196 | +13.07% | -40.67% | 0 | 4/0/0/0/0 | -0.201457 | REJECT |
| P7-Q40-T4-QPC0-bounded | 13.671 | 83,700 | 160,668 | +16.85% | -44.45% | 0 | 4/0/0/0/0 | -0.053802 | REJECT |

Reproduction: same generator, source, filter graph, FFmpeg 8.1.3, exact observed reference knobs, normalized PTS, geometry and metric gate as the prior report; each reference is encoded contemporaneously. Output is video-only 10-bit MKV. Local peak process RSS is not Railway total memory. Do not alter runtime admission or x265 fallback.

[Seven measured rows](av1-portrait25-bars-lower-crf-quality.jsonl).
