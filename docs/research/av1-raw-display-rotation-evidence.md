# Raw rotation evidence for optional AV1 memory estimates

![Controlled before/after rotation cases](av1-raw-display-rotation-evidence.svg)

**Controlled robustness reproduction, not a Railway failure report.** The actual MediaProfile parser truncates a fractional angle when building its legacy display-oriented integer, and defaults unparseable angles to zero. Nonfinite infinity raised an OverflowError in either raw rotation source. The optional AV1 floor previously accepted five ambiguous cases as the existing 512 MiB floor; it lacked the actual raw evidence check. This could qualify an unverified transform. Retain the integer display contract for ordinary consumers, tolerate overflow, and separately inspect the raw selected stream for optional preflight/retry. Require finite exact bounded orthogonal values consistent modulo360 with the flattened angle. Preserve no-metadata controls, ordinary autorotation, equivalent angles and the zero-tag fallback to a display matrix. No memory-floor value, encoder command, foreground codec, quality threshold or deployment changes.

| Input | Before | After |
|---|---|---|
| No rotation metadata | 512 MiB floor | 512 MiB floor |
| Exact +90° matrix | 512 MiB floor | 512 MiB floor |
| Exact −90° matrix | 512 MiB floor | 512 MiB floor |
| Exact 180° matrix | 512 MiB floor | 512 MiB floor |
| Tag 270°, matrix −90° | 512 MiB floor | 512 MiB floor |
| Tag 0°, matrix 90° | 512 MiB floor | 512 MiB floor |
| Matrix 90.6° | 512 MiB floor | Probe skipped |
| Tag 0.6° | 512 MiB floor | Probe skipped |
| Tag infinity | Parser exception | Probe skipped |
| Matrix −infinity | Parser exception | Probe skipped |
| Tag 90°, matrix 180° | 512 MiB floor | Probe skipped |
| Malformed tag | 512 MiB floor | Probe skipped |
| Matrix NaN | 512 MiB floor | Probe skipped |


Actual extracted parser and probe memory-floor functions were run on thirteen controlled ffprobe-shaped neutral payloads in both versions (26 rows). Six safe controls preserve the existing floor, five formerly ambiguous approvals now skip, two parser exceptions now produce a usable normalized profile but cannot qualify the optional probe. Tests cover the malformed/fractional/conflicting raw values and valid controls. No actual media defect or OOM was asserted.

[Raw controlled outcomes](av1-raw-display-rotation-evidence.jsonl).
