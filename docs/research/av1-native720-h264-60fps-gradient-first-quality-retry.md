# Actual preview deadline and bounded first-quality retry — gradient holdout

The independent P2/Q34.75 sample frontier is in [the measured report](av1-native720-h264-60fps-gradient-grid-quality-refinement.md). A fresh local actual-preview replay on the same 48s source used real FFmpeg, actual preview control flow and the two pinned VMAF model reports. Memory headroom/watchdog/semaphore were simulated; this is not a Railway or full-video benchmark.

![Actual preview statuses, budgets and exact sample parity](av1-native720-h264-60fps-gradient-first-quality-retry.svg)

| Trial | Wall seconds / budget | Result | Verified completed windows | Max metric deviation |
|---|---:|---|---:|---:|
| Existing P4/Q41 | 66.113 / 420 | local_full_quality | 0/3 | — |
| Lab P2/Q34.75 with 420s budget | 420.021 / 420 | preview_deadline | 2/3 | 8.88e-16 |
| Lab P2/Q34.75 with 480s budget | 411.684 / 480 | quality_size_sample_only | 3/3 | 8.88e-16 |
| First filtered-loss retry P4→P2/Q34.75 | 466.023 / 600 | quality_size_sample_only | 3/3 | 8.88e-16 |

The original 420-second trial was safely inconclusive during the last metric, not a quality pass. A new budget is only measured for explicit quality-first candidates; do not relax original-detail, chroma, banding, byte-size or identity gates.  The bounded retry charged the initial rejected P4 candidate to elapsed preview cost, never included its bytes in the P2 sample totals, and kept the deadline anchored to the original start. Discarded report metadata: 78,966 bytes / 18.550s. 

[Full bounded tool trace and parity](av1-native720-h264-60fps-gradient-first-quality-retry.json). No activation or production claims.

## Narrow report-only change

- Only an explicit full quality-first native 1280×720 H.264 8-bit BT.709 integer-60fps CRF28-reference preview may retry a **measured first filtered-fidelity failure** for P4/Q41. P2/Q34.75 is one fixed candidate, with no larger sample permitted and every independent original/filtered gate retained.
- No retry on an original-detail, banding, shared PSNR, malformed/inconclusive, later-window, or prior size-retry failure. The existing first-window size retry remains unchanged. The staged source and reference are rechecked before and during the retry; discarded candidate evidence is separate from the new recipe's findings.
- The bounded 600s overall deadline starts at original preview entry, not after the rejection. Per-candidate 90s timeout, memory admission and telemetry gates are unchanged. The observed first-negative path completed in 466.023s including the discarded attempt.
- Local focused harness: 38 exact scope cases, existing async scope/size-retry cases, 19 new quality-retry fault cases including memory denial, deadline, later/first failures, source/reference/candidate/stage changes, and 14 scout/report + 34 async quality tests passed. The actual rendered report is 3,276 characters. Full hosted CI remains required before merge.

The retry preserves the existing default speed-first behavior. The quality-first result is report-only and does not install a codec or preset.
