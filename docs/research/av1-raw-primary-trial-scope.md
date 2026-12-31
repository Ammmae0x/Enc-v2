# AV1 trial: validate explicit selected raw stream contradictions

![Actual controlled source qualification](av1-raw-primary-trial-scope.svg)

The trial expects a measured 1080p progressive H.2648 SDR source. A contradictory raw stream can invalidate the memory/quality scope even if flattened dimensions, codec and HDR fields match.

Cross-check available selected raw dimensions, codec, pixel format and positive raw bit depth; reject explicit raw PQ/HLG, nonzero (or explicitly invalid) rotation metadata, and an incompatible stream type or attached-picture disposition. The measured foreground floor, quality settings, existing raw cadence/field-order gates and nontrial policy remain unchanged. Absent optional raw fields retain the existing compatibility.

Controlled comparison of the actual policy functions: 8 explicit raw contradictions (UHD, HEVC, 10-bit format, PQ, HLG, display matrix rotation, rotation tag, attached picture) previously qualified both ordinary and exact cadence trial; all eight now reject. Two positive controls (exact matching raw values and absent optional raw metadata) still qualify. Additional regression tests check raw bit depth, invalid geometry/rotation and stream type, all three opt-in templates and fixed labels.

These are injected metadata cases, not actual private videos or production incidents. No live deployment or settings change.
