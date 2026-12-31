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
