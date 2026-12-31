# P5 quality-first: actual bounded staged preview samples

![Actual staged quality and size measurements](av1-native480p24-quality-first-p5-staged-samples.svg)

Regenerated the independent contrast source recipe (container hash recorded separately) and ran the actual `_extract_argv` and `_encode_argv` builders with the bounded AV1 governor. A 4s FFV1 stage at each 9/30/51s seek, fixed x265 CRF26 LA14 FT2 and CRF28 LA12 FT1 vs P5/Q32.5/T1/QPC3. All source/reference/candidate windows had exact 96 normalized decoded timestamps and 854×480 square 10-bit encoder output. All five full metric series compared. 6/6 sampled quality-size comparisons pass. This is direct evidence of the proposal's disposable stage commands, not the whole video or production admission. The real optional command also retains full source/sample identities, shared PSNR early scout, headroom and timeout.

| Offset | Reference | Reference B | P5 B | Size Δ | Weak | Worst VMAF Δ | Neg. windows V/S/Y/Cb/Cr | Gate |
|---|---|---:|---:|---:|---:|---:|---|---|
| 9 | x265-Q26 | 34,797 | 27,826 | -20.03% | 0 | +0.3517 | 0/0/0/0/0 | PASS |
| 9 | x265-Q28 | 30,497 | 27,826 | -8.76% | 0 | +0.4188 | 0/0/0/0/0 | PASS |
| 30 | x265-Q26 | 34,649 | 28,579 | -17.52% | 0 | +0.3811 | 0/0/0/0/0 | PASS |
| 30 | x265-Q28 | 29,833 | 28,579 | -4.20% | 0 | +0.9030 | 0/0/0/0/0 | PASS |
| 51 | x265-Q26 | 34,641 | 30,824 | -11.02% | 0 | +0.4675 | 0/0/0/0/0 | PASS |
| 51 | x265-Q28 | 31,611 | 30,824 | -2.49% | 0 | +1.1322 | 0/0/0/0/0 | PASS |

[Raw measured commands, geometry, timestamp hashes and metrics](av1-native480p24-quality-first-p5-staged-samples.jsonl).
