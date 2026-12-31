# P5 quality-first AV1: independent native HEVC8 480p24 holdouts

![Actual full-source quality-size measurements](av1-native480p24-hevc8-quality-first-p5-holdout.svg)

**Research only.** Two new neutral 60-second HEVC8 854×480 integer24 inputs with exact measured metadata (progressive, square, tv/left, absent SDR tags, zero origin, non-attached picture), distinct SHA-256, each 1,440 matched decoded PTS. P5/Q32.5 and P5/Q33 T1/QPC3 tested against actual fixed x265 CRF26 LA14 FT2 and CRF28 LA12 FT1. Earlier matched source passed both references, but these holdouts are independent. 4/8 candidate/reference quality-size gates passed; speed is a reported tradeoff. Compare fidelity against the same filtered source, not a visual judgment about production footage.

## native854x480p24 HEVC8 holdout-contrast

Source SHA-256 `4325a12a8129173b310d823158c46fd512e76320e7c0f3a178c2933ab51030a7`.

### x265-Q26 (24.637s; 448,491 B; peak 224,404 KiB)

| Candidate | Seconds | Bytes | Peak KiB | Size Δ | Speed Δ | Mean VMAF Δ | Worst 1s VMAF | Weak | Neg. windows V/S/Y/Cb/Cr | Gate |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---|---|
| P5-Q32.5-T1-QPC3-bounded | 30.912 | 352,831 | 192,180 | -21.33% | -25.47% | +0.6207 | +0.3333 | 0 | 0/0/0/0/0 | PASS |
| P5-Q33-T1-QPC3-bounded | 30.568 | 343,755 | 192,448 | -23.35% | -24.07% | +0.6134 | +0.2504 | 0 | 0/0/0/0/0 | PASS |

### x265-Q28 (23.752s; 392,468 B; peak 216,736 KiB)

| Candidate | Seconds | Bytes | Peak KiB | Size Δ | Speed Δ | Mean VMAF Δ | Worst 1s VMAF | Weak | Neg. windows V/S/Y/Cb/Cr | Gate |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---|---|
| P5-Q32.5-T1-QPC3-bounded | 30.912 | 352,831 | 192,180 | -10.10% | -30.14% | +0.9379 | +0.4428 | 0 | 0/0/0/0/0 | PASS |
| P5-Q33-T1-QPC3-bounded | 30.568 | 343,755 | 192,448 | -12.41% | -28.70% | +0.9305 | +0.3887 | 0 | 0/0/0/0/0 | PASS |

## native854x480p24 HEVC8 holdout-motion

Source SHA-256 `1f484f791dde14140a1511c660fee537c4edd3ea0c47c0851980547cca330a69`.

### x265-Q26 (39.604s; 6,060,248 B; peak 224,708 KiB)

| Candidate | Seconds | Bytes | Peak KiB | Size Δ | Speed Δ | Mean VMAF Δ | Worst 1s VMAF | Weak | Neg. windows V/S/Y/Cb/Cr | Gate |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---|---|
| P5-Q32.5-T1-QPC3-bounded | 61.012 | 6,921,965 | 183,284 | +14.22% | -54.06% | +2.0203 | +1.5765 | 0 | 0/0/0/0/0 | REJECT |
| P5-Q33-T1-QPC3-bounded | 59.922 | 6,557,085 | 183,296 | +8.20% | -51.30% | +1.8859 | +1.5115 | 0 | 0/0/0/0/0 | REJECT |

### x265-Q28 (37.028s; 4,660,065 B; peak 215,768 KiB)

| Candidate | Seconds | Bytes | Peak KiB | Size Δ | Speed Δ | Mean VMAF Δ | Worst 1s VMAF | Weak | Neg. windows V/S/Y/Cb/Cr | Gate |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---|---|
| P5-Q32.5-T1-QPC3-bounded | 61.012 | 6,921,965 | 183,284 | +48.54% | -64.77% | +3.5738 | +2.8122 | 0 | 0/0/0/0/0 | REJECT |
| P5-Q33-T1-QPC3-bounded | 59.922 | 6,557,085 | 183,296 | +40.71% | -61.83% | +3.4393 | +2.8649 | 0 | 0/0/0/0/0 | REJECT |

## Decision and limitations

The earlier regenerated matched fixture was not a distinct holdout; its x265 Q26 output packet signature, size and metric means matched the preceding sweeps even though each generated Matroska container SHA differs. Here the contrast and motion fixtures are newly generated different source recipes. P5/Q32.5 and P5/Q33 satisfy both full-video quality-size references on the contrast fixture; both preserve all measured local quality on the motion fixture but are too large (+14.22% / +8.20% vs actual Q26), so motion is a size rejection despite a strong fidelity margin. There is no global P5 adoption. For explicit quality-first **preview only**, P5/Q32.5 is the conservative proposal within exact native metadata scope and must pass actual output size and full sampled quality; the standard fast preview and all other shapes are unchanged. Higher CRFs for motion are a separate measured frontier, not assumed safe.

## Reproduction

Pinned FFmpeg8.1.3, two lab cores, sources generated HEVC8 x265 ultrafast CRF20, GOP96, native 854×480p24. Contrast holdout uses `testsrc`, vflip, contrast .92 brightness −.027 (8–51s), noise seed83421. Motion holdout uses `testsrc2`, contrast .88 brightness −.01 (15–48s), 24px grid at 8% white, noise seed91873. Source and output metadata, exact packet signatures, actual governor parameters and raw local metric values logged. No generalized source eligibility or live changes. Existing runtime safety, fallback and manual production controls preserved.

[Eight measured rows](av1-native480p24-hevc8-quality-first-p5-holdout.jsonl).

## Report control and fidelity transparency

Actual extracted entrypoint verification: eleven mismatched source/recipe conditions retain the existing recipe; four controlled default/quality-first and Q26/Q28 cases confirm P5/Q32.5 only for quality-first, default P9/Q42 unchanged, full lossless staging and workspace cleanup. Separate 120 paired controlled full-scout comparisons preserve previous status and exact worst-window values while calculating the mean deltas and counts of negative local windows from the same metric rows. A positive average never hides a local failure. Those are controlled control-flow/numerical checks, not encoded quality evidence. [Raw verification](av1-native480p24-quality-first-p5-controlled.jsonl).
