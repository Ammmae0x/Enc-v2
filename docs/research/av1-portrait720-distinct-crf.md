# 720×1280 distinct portrait: higher-CRF convergence

![Measured distinct-source full candidate frontier](av1-portrait720-distinct-crf.svg)

This is the exact deterministic 60-second distinct input recipe used in [the previous frontier](av1-portrait720x1280-frontier.md), generated again. The three initially tested candidates P9/Q38, P8/Q38.25 and P8/Q41 all failed size. The two runs have different source container SHA-256 (`d0c2e23b53557aa711d3dedf889d9a75157fceb85e02f415305feb064f507bf3`, `20c4af43719f64e04e9a58f4b0da57718d3fcbd3b3adb705ca8003f5965ebfb4`), but their independently encoded x265 reference video packet fingerprints (`f6a9946dba85ab3628ccd6f526a8a0a6f5a4a2f4b761f13dc7ffc31625084f6e`, 1,800 packets), exact normalized decoded PTS and output bytes (382,799 B) match. Each speed comparison uses its own contemporaneous reference. No private media or actual Railway measurement.

| Candidate | x265 s | AV1 s | AV1 bytes | Size Δ | Speed gain | Peak process KiB reference / candidate | Weak | Gate |
|---|---:|---:|---:|---:|---:|---:|---:|---|
| P9-Q38-T4-QPC0 | 23.349 | 14.471 | 480,550 | +25.54% | +38.02% | 204,168 / 138,644 | 0 | size reject |
| P8-Q38.25-T4-QPC0 | 23.349 | 18.010 | 432,302 | +12.93% | +22.87% | 204,168 / 163,072 | 0 | size reject |
| P8-Q41-T4-QPC0 | 23.349 | 17.834 | 388,781 | +1.56% | +23.62% | 204,168 / 162,604 | 0 | size reject |
| P8-Q42-T4-QPC0 | 23.983 | 18.327 | 378,471 | -1.13% | +23.58% | 204,208 / 157,436 | 0 | PASS |
| P8-Q43-T4-QPC0 | 23.983 | 18.183 | 370,603 | -3.19% | +24.18% | 204,208 / 157,392 | 0 | PASS |
| P8-Q44-T4-QPC0 | 23.983 | 18.105 | 359,392 | -6.11% | +24.51% | 204,208 / 157,856 | 0 | PASS |

Worst local candidate-minus-reference 30-frame averages (each of 60 windows):

| Candidate | VMAF | SSIM | Y | Cb | Cr |
|---|---:|---:|---:|---:|---:|
| P8-Q42-T4-QPC0 | +0.213854 | +0.000273 | +3.976514 | +3.714325 | +3.753006 |
| P8-Q43-T4-QPC0 | +0.176800 | +0.000253 | +3.047159 | +3.412865 | +3.161329 |
| P8-Q44-T4-QPC0 | +0.098981 | +0.000272 | +3.037602 | +3.229512 | +3.142769 |

CRF42 is the lowest tested passing choice and has the strongest worst-window VMAF margin among these higher CRFs. CRF43/44 also pass on this one fixture. The separate 720×1280 motion source failed strict metrics at the lower CRF41 and must not be generalized. Any additional proposal must remain report-only and prove the actual full preview/verified stage on a longer input. No output codec activation.

## Actual experimental long-input report path

An independent 600-second neutral 720×1280 integer30 H.2648 source with the same distinct pattern recipe but longer contrast/noise interval 120–470s. Exact primary metadata, verified zero origin and 406×720/SAR405:406 lossless stage. The experimental entrypoint admits only full preview with actual visual span ≥600s; quick/short/fractional/25fps and nonzero/missing origin remain unmatched. The actual stage/codec validation, source identity, admission, size/speed, PSNR, full quality and overhead gates remain unchanged. Each research proposal is run separately, not as an automatic retry.

| Candidate | Actual elapsed | Result | Sample count | Net projection |
|---|---:|---|---:|---:|
| P8/Q42 | 27.980s | `full_sample_evidence` / `sample_only` | 3 | +36.176s |

![Actual verified 600-second portrait preview](av1-portrait720-long-preview.svg)

P8/Q42 is the first measured actual positive proposal in this exact family. No result from another recipe is combined.

| Offset | Reference B | Candidate B | Reference seconds | Candidate seconds | Full gate |
|---:|---:|---:|---:|---:|---|
| 300 | 28,777 | 26,310 | 1.808 | 1.191 | PASS; 0 weak |
| 90 | 29,051 | 28,255 | 1.534 | 1.101 | PASS; 0 weak |
| 510 | 29,441 | 28,297 | 1.512 | 1.084 | PASS; 0 weak |

Worst one-second metric deltas in each final window:

| Offset | VMAF | SSIM | Y | Cb | Cr |
|---:|---:|---:|---:|---:|---:|
| 300 | +0.859617 | +0.000494 | +5.005040 | +4.823069 | +4.683211 |
| 90 | +0.709164 | +0.000307 | +4.506386 | +4.439338 | +4.155734 |
| 510 | +0.682419 | +0.000291 | +4.559514 | +4.475662 | +4.519854 |

All three final stage/source/output timestamp and geometry witnesses passed; scratch cleaned. Controlled stage metadata and full/long scope tests passed locally. The initial full-file motion screens remain counterexamples; no global preset change or production admission.

## Separate 30-second motion refinement screen

Same deterministic 30s motion source recipe as the earlier Tune1 screen; independently regenerated container. Contemporaneous x265 reference: 16.422s, 1,504,094 bytes, process peak 205,576 KiB. The QPC/tune refinement tests retain the complete per-frame strict gate; do not generalize from this shorter source.

| Candidate | Wall | Size Δ | Speed gain | Weak | Negative windows | Verdict |
|---|---:|---:|---:|---:|---|---|
| P8-Q36-T4-QPC2 | 16.855s | +4.57% | -2.64% | 59 | none | Reject |
| P8-Q35-T4-QPC3 | 16.529s | +3.17% | -0.65% | 55 | none | Reject |
| P7-Q36-T4-QPC2 | 22.479s | -7.68% | -36.88% | 42 | none | Reject |
| P7-Q34.75-T1-QPC2 | 17.774s | -0.40% | -8.23% | 3 | float_ssim 1 | Reject |
| P7-Q34.5-T1-QPC2 | 17.238s | +2.26% | -4.97% | 2 | none | Reject |
| P7-Q34.5-T1-QPC3 | 16.294s | -5.91% | +0.78% | 4 | float_ssim 4 | Reject |

This is a separate motion screening matrix, not evidence that the distinct-source CRF setting is suitable on motion. Candidate selection and preview gating remain source-specific.

### Independent repeated-motion long input: rejection retained

A neutral 60s `testsrc2` 720×1280 H.2648 motion fixture was stream-copied ten times to exact 600s (repeated fixture, not a separate full-length corpus). The same experimental verified full/long P8/Q42 path produced the first 300s sample at 200,617 → 154,490 bytes and 2.166 → 1.832s, but the actual shared scout rejected local chroma (worst Cr PSNR −0.178 dB, Y +0.475/Cb +0.688). It stopped at `local_psnr` after 6.610s, no full quality metric invocation or later window. Exact sampled stage/source verification and scratch cleanup completed. The positive distinct input therefore does not circumvent the per-source rejection gate on motion.
