# Disallow conflicting display-color metadata in AV1 quality evidence

![Actual metadata-aware RGB display difference and measured qualification outcomes](av1-scout-display-color-witness.svg)

The shared scout verifies geometry, progressive cadence, precision and independent frame timestamps, but the generic path previously allowed explicit conflicts in color range, matrix, transfer or primaries between source, reference and candidate. Pixel-domain scores and displayed color do not by themselves prove equivalent interpretation of the signal.

## Actual neutral media witness

A 4-second, 24-fps testsrc2 FFV1 sample is losslessly copied into a second container, changing only the matrix tag from BT.709 to SMPTE 170M. FFprobe confirms both declarations, 10-bit 320×180 geometry, the same range, transfer and primaries. Every decoded native YUV frame SHA-256 matches (96/96). Metadata-aware FFmpeg RGB conversion nevertheless changes 57,504/57,600 pixels of the shown frame; mean absolute R/G/B differences are 1.677/23.224/1.141 out of 255. The metric graph reports VMAF 99.253, SSIM 0.968821 and PSNR Y 25.753 dB. This illustrates why a high VMAF alone is not equivalent to display color, **not** that every metric or the final strict five-metric gate would pass.

A separate limited-to-full range metadata-only witness likewise has 96/96 equal raw frame hashes, but RGB output differs. The existing metric graph detects a loss (VMAF 66.273), so this is not an assertion that raw metrics ignore all metadata. The point is to decline incomparable known display declarations before interpreting any fidelity result.

## Fix and verification

- The same existing scout qualification method, run with exact old and new source functions, accepted all 12 injected explicit color conflicts before; it rejects all 12 after. Three matching/unknown-metadata controls continue to qualify.
- Compare explicit known range, matrix, transfer and primaries across source, reference and candidate, including contradictory flattened vs raw stream fields. Missing/unknown metadata remains unknown; do not pretend it proves equivalence. Preserve existing source-specific chroma-location rules.
- Added 15 parameterized qualifier cases plus one async regression verifying a known conflict never starts the metric runner. The local isolated exact-function harness passed; hosted CI verifies integration.
- [Measured report and qualification outcomes](av1-scout-display-color-witness.json). No changes to encode parameters, size/quality thresholds, memory budget, or deployment.

This is an isolated synthetic witness, not evidence that an actual production video suffered this error.
