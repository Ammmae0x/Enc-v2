# Native 720p60 gradient quality and chroma frontier

![Measured result](av1-native720-h264-gradient60-q26-chroma-frontier.svg)

![Representative matched decoded crops (frame 45, not weak frame 150)](av1-native720-h264-gradient60-q26-chroma-frontier-crops.jpg)

Controlled neutral source, 48 seconds. All windows have identical staged decoded SHA-256, exact normalized timestamps, output geometry and validated display metadata. Reference x265 fast Q26, LA14, FT2, pools2. Candidate libsvtav1 P2 Tune1 QPC3 H2 TF0 LP1 LA8 with no grain. Sizes below are video-only containers.

| Offset | Recipe | Size change | Original VMAF V0 / V1 | Weak hits | Negative 1s hits | Worst original Cb | Seconds | Peak KiB | Gate |
|---:|---|---:|---|---:|---:|---:|---:|---:|---|
| 7s | P2-Q34.75-T1-QPC3-TF0-H2 | -18.745071% | +1.495798 / +1.965820 | 2 | 2 | -0.021587 dB | 87.294 | 224,836 | Reject |
| 7s | P2-Q33.5-T1-QPC3-TF0-H2 | -10.873362% | +1.797207 / +2.377509 | 0 | 0 | +0.111643 dB | 82.750 | 225,236 | Pass |
| 24s | P2-Q34.75-T1-QPC3-TF0-H2 | -26.528351% | +3.081908 / +2.007445 | 0 | 0 | +0.874949 dB | 88.084 | 231,552 | Pass |
| 24s | P2-Q33.5-T1-QPC3-TF0-H2 | -18.097244% | +3.446751 / +2.386314 | 0 | 0 | +1.039274 dB | 106.987 | 231,168 | Pass |
| 40s | P2-Q34.75-T1-QPC3-TF0-H2 | -22.036070% | +2.113158 / +1.969552 | 0 | 4 | -0.282781 dB | 80.462 | 226,520 | Reject |
| 40s | P2-Q33.5-T1-QPC3-TF0-H2 | -12.959605% | +2.339339 / +2.319381 | 0 | 2 | -0.078899 dB | 78.993 | 227,016 | Reject |
| 40s | P2-Q33-T1-QPC3-TF0-H2 | -10.483146% | +2.376853 / +2.433983 | 0 | 2 | -0.027799 dB | 81.803 | 225,900 | Reject |
| 40s | P2-Q32.5-T1-QPC3-TF0-H2 | -6.277244% | +2.431720 / +2.638544 | 0 | 0 | +0.092618 dB | 82.958 | 226,896 | Pass |

The Q34.75 early window has weak-frame observations at frame 150 and a sub-zero chroma block despite positive mean VMAF. Q33.5 passes early and middle; the late noise window remains a strict-failure because original Cb drops despite better average quality. Q33 reduces the worst Cb loss to −0.027799 dB but still fails. Q32.5 restores a positive +0.092618 dB worst Cb margin with zero weak or negative observations and 6.277244% fewer bytes. Q32.5 has only been tested at the late offset so far; it is not a common or production preset. No quality threshold was relaxed. These are local sample results, not full-video or Railway measurements. Time is reported, not an acceptance metric for quality-first research; the existing 120s per-candidate probe guard is unchanged.

[Exact sanitized evidence](av1-native720-h264-gradient60-q26-chroma-frontier.json).
