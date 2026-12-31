# P5 Q34 fine motion calibration: two full-source quality-size tests

![Actual measured fine-Q34 results](av1-native480p24-hevc8-motion-dual-q34.svg)

**Research only.** Earlier P5 Q34.5 passed original motion but on a distinct pan-motion source two frames lost more than two VMAF points. Q34.0 is a finer, quality-first CRF candidate. Regenerated both neutral source recipes separately using exact native HEVC8 854×480p24 metadata; distinct file hashes and exact decoded PTS, 60s, 1,440 frames each. 2/2 pass. The effective x265 Q26 target uses LA14 FT2, fast, existing filter, and all five per-second local quality metrics. Speed is a reported tradeoff.

| Source | Q26 bytes | P5 bytes | Size Δ | Mean VMAF Δ | Worst 1s VMAF | Weak | Neg windows V/S/Y/Cb/Cr | Gate |
|---|---:|---:|---:|---:|---:|---:|---|---|
| native854x480p24 HEVC8 original-motion | 6,060,248 | 5,933,296 | -2.09% | +1.6211 | +1.2595 | 0 | 0/0/0/0/0 | PASS |
| native854x480p24 HEVC8 independent-pan-motion | 8,189,522 | 7,673,075 | -6.31% | +1.4478 | +0.6807 | 0 | 0/0/0/0/0 | PASS |

[Actual measured rows, source metadata and governed argv](av1-native480p24-hevc8-motion-dual-q34.jsonl). No runtime or live change; actual disposable sample verification before any new report-only candidate.
