# AV1 P3/Q32 gradient chroma frontier — report-only

![Measured size and chroma gates](av1-native720-gradient60-p3-q32-chroma-frontier.svg)

![Representative actual decoded crops](av1-native720-gradient60-p3-q32-chroma-frontier-crops.jpg)

Exact 48s synthetic native 720p60 H.264 BT.709 gradient/grid/noise source. Reference x265 fast CRF26, LA14, filter threads 2, pools2. P3 Q32 Tune1 QPC3 H2 TF0 LP1 LA8 compared against the same staged frames and display-color metadata.

| Offset | Variant | Size change | Original VMAF V0/V1 | Weak / negative local hits | Worst original Cb | Encode seconds | Gate |
|---:|---|---:|---|---:|---:|---:|---|
| 7 | P3-Q32-T1-QPC3-TF0-H2 | -5.529162% | +1.499736/+1.728453 | 0/2 | -0.103910 dB | 45.137 | Reject |
| 7 | P3-Q32-T1-QPC3-TF0-H2-U4 | -5.529162% | +1.499736/+1.728453 | 0/2 | -0.103910 dB | 43.938 | Reject |
| 7 | P3-Q32-T1-QPC3-TF0-H2-U8 | -5.529162% | +1.499736/+1.728453 | 0/2 | -0.103910 dB | 42.922 | Reject |
| 24 | P3-Q32-T1-QPC3-TF0-H2 | -3.377290% | +3.416520/+2.467391 | 0/0 | +1.034659 dB | 59.285 | Pass |
| 40 | P3-Q32-T1-QPC3-TF0-H2 | -6.699830% | +2.035416/+2.065621 | 0/0 | +0.037617 dB | 44.147 | Pass |
| 40 | P3-Q32.5-T1-QPC3-TF0-H2 | -9.623831% | +1.914450/+1.999322 | 1/2 | -0.036254 dB | 42.955 | Reject |

P3 Q32 passes middle and late windows but fails the early Cb block. The early U-plane DC/AC qindex offsets −4 and −8 are not effective on this exact recipe: same output packet hash, byte count and unchanged metrics as baseline. Do not infer that assigning a valid option changes emitted bitstreams or quality. P3 Q32 late uses 112158 B vs P2 Q32.5 112666 B, with lower mean VMAF but both pass the individual x265-relative gates. No common recipe, no runtime change or relaxed quality thresholds. Local synthetic sample evidence only.

[Exact local evidence](av1-native720-gradient60-p3-q32-chroma-frontier.json).
