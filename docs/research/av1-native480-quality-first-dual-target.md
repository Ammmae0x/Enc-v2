# Native 480p quality-first: both filtered and original-scale targets

![Measured dual-target sample gate](av1-native480-quality-first-dual-target.svg)

**Research only.** Regenerated neutral 60s motion source. Actual staged encoder builders and prospective full-VMAF command builders, three FFV1 4s windows at 9/30/51s. All 96 exact normalized decoded PTS; output packet signatures and bytes exactly match the prior #1068 experiment for each selected codec/CRF. Both encoders still apply the existing scale+denoise chain; the original-scale metric target omits denoise, retaining decoded source detail. A candidate must pass both existing and original-source gates; no size, memory, timing or source identity relaxation. 6/6 mapped alternate windows pass both full local gates.

| Offset | Reference | Candidate | Target | Bytes Δ | Worst VMAF | Weak | Negative 1s V/S/Y/Cb/Cr | Gate |
|---|---|---|---|---:|---:|---:|---|---|
| 9 | x265-Q26 | P5-Q34-T1-QPC3 | filtered | -0.811% | +1.75626 | 0 | 0/0/0/0/0 | PASS |
| 9 | x265-Q26 | P5-Q34-T1-QPC3 | original_scale | -0.811% | +1.74953 | 0 | 0/0/0/0/0 | PASS |
| 9 | x265-Q28 | P5-Q36.5-T1-QPC3 | filtered | -4.860% | +2.33901 | 0 | 0/0/0/0/0 | PASS |
| 9 | x265-Q28 | P5-Q36.5-T1-QPC3 | original_scale | -4.860% | +2.29037 | 0 | 0/0/0/0/0 | PASS |
| 30 | x265-Q26 | P5-Q34-T1-QPC3 | filtered | -5.249% | +1.73565 | 0 | 0/0/0/0/0 | PASS |
| 30 | x265-Q26 | P5-Q34-T1-QPC3 | original_scale | -5.249% | +1.69311 | 0 | 0/0/0/0/0 | PASS |
| 30 | x265-Q28 | P5-Q36.5-T1-QPC3 | filtered | -5.181% | +2.43490 | 0 | 0/0/0/0/0 | PASS |
| 30 | x265-Q28 | P5-Q36.5-T1-QPC3 | original_scale | -5.181% | +2.39859 | 0 | 0/0/0/0/0 | PASS |
| 51 | x265-Q26 | P5-Q34-T1-QPC3 | filtered | -1.559% | +1.73379 | 0 | 0/0/0/0/0 | PASS |
| 51 | x265-Q26 | P5-Q34-T1-QPC3 | original_scale | -1.559% | +1.73363 | 0 | 0/0/0/0/0 | PASS |
| 51 | x265-Q28 | P5-Q36.5-T1-QPC3 | filtered | -5.202% | +2.55698 | 0 | 0/0/0/0/0 | PASS |
| 51 | x265-Q28 | P5-Q36.5-T1-QPC3 | original_scale | -5.202% | +2.54261 | 0 | 0/0/0/0/0 | PASS |

Actual code control scenarios (13 direct helper/report and 14 entrypoint cases) verify both gates, original-only loss, invalid metrics, stage mutation, original scope rejection, existing size/time/memory behavior and cleanup. All original target metric probes have the same bounded per-process memory/deadline settings; overall preview deadline remains unchanged. No live activation.

[Raw measurements](av1-native480-quality-first-dual-target.jsonl) · [Controlled helper tests](av1-native480-quality-first-dual-target-controlled.jsonl) · [Controlled entrypoint tests](av1-native480-quality-first-dual-target-integration.jsonl).

**Measured cost:** the six additional original-scale metric subprocesses for Q26/Q34 total 18.485s, maximum process RSS 128,036 KiB; Q28/Q36.5 total 19.230s, maximum 126,568 KiB. This is isolated stage measurement, not total preview latency or Railway cgroup pressure. Existing 120s overall preview deadline and 25s per-metric deadline remain unchanged and are charged for this work.
