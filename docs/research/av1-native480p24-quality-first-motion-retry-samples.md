# P5 motion: actual staged sample quality-size alternate evidence

![Actual staged sample measured comparisons](av1-native480p24-quality-first-motion-retry-samples.svg)

**Research only.** Regenerated exact recipe of the original neutral high-motion 60s holdout. Actual `_extract_argv` and `_encode_argv` with bounded FFmpeg governor on 9/30/51s lossless stages, all 96 exact normalized decoded PTS per output. x265 Q26 LA14 FT2, Q28 LA12 FT1, initial P5/Q32.5 T1 QPC3 and higher CRFs measured using the same stage and reference. 6/6 selected alternate/reference quality-size comparisons pass. A passed sample is not full-source evidence and does not activate a codec. Both reference and candidate evaluated against the same filtered input; speed reported.

| Offset | Reference | Candidate | Bytes Δ | Worst VMAF | Weak | Neg windows V/S/Y/Cb/Cr | Gate |
|---|---|---|---:|---:|---:|---|---|
| 9 | x265-Q26 | P5-Q32.5-T1-QPC3 | +15.90% | +2.0717 | 0 | 0/0/0/0/0 | REJECT |
| 9 | x265-Q28 | P5-Q32.5-T1-QPC3 | +53.11% | +3.5304 | 0 | 0/0/0/0/0 | REJECT |
| 9 | x265-Q26 | P5-Q34-T1-QPC3 | -0.81% | +1.7563 | 0 | 0/0/0/0/0 | PASS |
| 9 | x265-Q28 | P5-Q34-T1-QPC3 | +31.04% | +3.1609 | 0 | 0/0/0/0/0 | REJECT |
| 9 | x265-Q26 | P5-Q36.5-T1-QPC3 | -27.98% | +0.8243 | 0 | 0/0/0/0/0 | PASS |
| 9 | x265-Q28 | P5-Q36.5-T1-QPC3 | -4.86% | +2.3390 | 0 | 0/0/0/0/0 | PASS |
| 30 | x265-Q26 | P5-Q32.5-T1-QPC3 | +10.88% | +2.2061 | 0 | 0/0/0/0/0 | REJECT |
| 30 | x265-Q28 | P5-Q32.5-T1-QPC3 | +44.07% | +3.5470 | 0 | 0/0/0/0/0 | REJECT |
| 30 | x265-Q26 | P5-Q34-T1-QPC3 | -5.25% | +1.7356 | 0 | 0/0/0/0/0 | PASS |
| 30 | x265-Q28 | P5-Q34-T1-QPC3 | +23.11% | +3.0348 | 0 | 0/0/0/0/0 | REJECT |
| 30 | x265-Q26 | P5-Q36.5-T1-QPC3 | -27.02% | +1.0710 | 0 | 0/0/0/0/0 | PASS |
| 30 | x265-Q28 | P5-Q36.5-T1-QPC3 | -5.18% | +2.4349 | 0 | 0/0/0/0/0 | PASS |
| 51 | x265-Q26 | P5-Q32.5-T1-QPC3 | +14.84% | +2.1178 | 0 | 0/0/0/0/0 | REJECT |
| 51 | x265-Q28 | P5-Q32.5-T1-QPC3 | +50.41% | +3.5571 | 0 | 0/0/0/0/0 | REJECT |
| 51 | x265-Q26 | P5-Q34-T1-QPC3 | -1.56% | +1.7338 | 0 | 0/0/0/0/0 | PASS |
| 51 | x265-Q28 | P5-Q34-T1-QPC3 | +28.94% | +3.1886 | 0 | 0/0/0/0/0 | REJECT |
| 51 | x265-Q26 | P5-Q36.5-T1-QPC3 | -27.62% | +1.1022 | 0 | 0/0/0/0/1 | REJECT |
| 51 | x265-Q28 | P5-Q36.5-T1-QPC3 | -5.20% | +2.5570 | 0 | 0/0/0/0/0 | PASS |

[Actual raw sample measurements and codec argv](av1-native480p24-quality-first-motion-retry-samples.jsonl). No live settings.

[Controlled entrypoint scenarios (12 cases)](av1-native480p24-quality-first-motion-retry-controlled.jsonl). Both alternatives passed all three actual sample comparisons and have independent full-source evidence for their own reference; the bounded first-window size retry is report-only.
