# Portrait 720×1280p25 H2648 — dual effective x265 CRF frontier

![Measured dual-reference candidate frontier](av1-portrait720x1280p25-dual-crf-frontier.svg)

**Research only.** Actual production logs have shown both CRF26 and CRF28 depending on source. This synthetic benchmark explicitly measures both CRF values with contemporaneous references rather than assuming one global baseline. It isolates CRF while holding the other x265 knobs fixed (lookahead14 and filter_threads2); an observed production CRF28 job instead used lookahead12 and filter_threads1, so that exact effective configuration is reserved for the follow-up fine sweep. GOP100 here is the four-second cadence for 25fps, not a copy of a different source's GOP. None of six candidates passes either full strict gate. No runtime change.

## Motion

x265 CRF26: 28.673s, 2,965,046 B, peak 205,116 KiB. x265 CRF28: 27.484s, 2,230,829 B, peak 204,972 KiB.

| Candidate | Reference | Seconds | Bytes | Peak KiB | Faster | Size Δ | Weak | Negative windows (V/S/Y/Cb/Cr) | Gate |
|---|---|---:|---:|---:|---:|---:|---:|---|---|
| P8-Q38.25-T4-QPC0-bounded | x265-Q26 | 29.576 | 2,917,613 | 165,004 | -3.15% | -1.60% | 86 | 0/0/0/0/0 | REJECT |
| P8-Q38.25-T4-QPC0-bounded | x265-Q28 | 29.576 | 2,917,613 | 165,004 | -7.61% | +30.79% | 28 | 0/0/0/0/0 | REJECT |
| P8-Q41-T4-QPC0-bounded | x265-Q26 | 29.553 | 2,310,929 | 160,052 | -3.07% | -22.06% | 110 | 0/0/0/0/48 | REJECT |
| P8-Q41-T4-QPC0-bounded | x265-Q28 | 29.553 | 2,310,929 | 160,052 | -7.53% | +3.59% | 45 | 0/0/0/0/0 | REJECT |
| P8-Q42.5-T4-QPC0-bounded | x265-Q26 | 27.560 | 2,078,065 | 160,188 | +3.88% | -29.91% | 142 | 1/0/0/2/60 | REJECT |
| P8-Q42.5-T4-QPC0-bounded | x265-Q28 | 27.560 | 2,078,065 | 160,188 | -0.28% | -6.85% | 56 | 0/0/0/0/0 | REJECT |

## Distinct

x265 CRF26: 21.050s, 349,385 B, peak 203,252 KiB. x265 CRF28: 20.215s, 324,588 B, peak 203,576 KiB.

| Candidate | Reference | Seconds | Bytes | Peak KiB | Faster | Size Δ | Weak | Negative windows (V/S/Y/Cb/Cr) | Gate |
|---|---|---:|---:|---:|---:|---:|---:|---|---|
| P8-Q38.25-T4-QPC0-bounded | x265-Q26 | 15.634 | 399,888 | 157,092 | +25.73% | +14.45% | 0 | 0/0/0/0/0 | REJECT |
| P8-Q38.25-T4-QPC0-bounded | x265-Q28 | 15.634 | 399,888 | 157,092 | +22.66% | +23.20% | 0 | 0/0/0/0/0 | REJECT |
| P8-Q41-T4-QPC0-bounded | x265-Q26 | 15.987 | 361,276 | 157,756 | +24.05% | +3.40% | 0 | 0/0/0/0/0 | REJECT |
| P8-Q41-T4-QPC0-bounded | x265-Q28 | 15.987 | 361,276 | 157,756 | +20.92% | +11.30% | 0 | 0/0/0/0/0 | REJECT |
| P8-Q42.5-T4-QPC0-bounded | x265-Q26 | 15.734 | 351,148 | 157,436 | +25.25% | +0.50% | 0 | 1/0/0/0/0 | REJECT |
| P8-Q42.5-T4-QPC0-bounded | x265-Q28 | 15.734 | 351,148 | 157,436 | +22.17% | +8.18% | 0 | 0/0/0/0/0 | REJECT |

## Reproduction
Two neutral native 720×1280 H2648 integer25 60s square-pixel sources. Motion testsrc2 and distinct testsrc with contrast .72/brightness −.04 at t=12–47 and noise alls4 seed89127; source H264 ultrafast CRF20, GOP100, threads2. FFmpeg 8.1 pinned; Lanczos downscale cap720 plus hqdn3d=1.2:1.2:4:4, exact output 406×720, SAR405:406, yuv420p10le. Both x265 refs fast, pools2, frame-threads1, rc-lookahead14, aq-mode2, no-sao1, deblock=-1,-1, strong-intra-smoothing0. SVT actual bounded P8/T4/QPC0, LP1/H4/LA8/filter_threads1. Exact normalized 1500 decoded PTS on all outputs, 60 one-second windows, all five metrics and weak frame count. Evaluate each candidate against both refs independently. RSS is local FFmpeg process peak.

## Decision
Motion never passes: even the smaller P8/Q42.5 candidate loses 142 frames >2 VMAF points versus CRF26 and 56 versus CRF28; speed fails CRF28. Distinct P8/Q42.5 is 25.25% faster than CRF26 and 22.17% faster than CRF28, zero weak, but 0.50%/8.18% larger respectively; one local VMAF window regresses relative to CRF26. Finer higher-CRF sweep is a separate report-only experiment. No generalization or deployment.

[Exact measured ten rows](av1-portrait720x1280p25-dual-crf-frontier.jsonl).
