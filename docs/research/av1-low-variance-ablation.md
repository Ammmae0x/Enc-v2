# AV1 Q36.5: low-variance detail retention and compression

**Report only; no runtime changes.** The [previous Q-scale experiment](av1-qscale-ablation.md) removed weak frames at Q35 strength 1 but exceeded x265 size and worsened CAMBI. This follow-up fixes Q36.5, scale compression strength 1, P4 LP1, QM and TF2 at identical 720p geometry, and compares variance boost off, mild (1), and gentle (2). [SVT-AV1 documentation](https://gitlab.com/AOMediaCodec/SVT-AV1/-/blob/master/Docs/Appendix-Variance-Boost.md) describes extra bit allocation to low-contrast blocks; this experiment tests the cost of that mechanism rather than assuming it improves banding.

![Observed file size and weak-frame tradeoff](av1-low-variance-ablation.svg)

Same known tuning sample: first 100 native 1080p25 frames of rush_hour, 1080p display, equal 720p x265 Q26/LA14 fast and SVT outputs. Exact source/stage hashes, pixel hashes, 100 native presentation clocks and packet/file sizes were checked; every remeasured reference metric matches the prior report. Two logical CPUs; RSS is local encoder child peak, not combined 1 GB Railway cgroup.

| Candidate | File Δ | Packet Δ | VMAF v0/v1 Δ | Weak v0/v1 | Raw CAMBI peak Δ | RSS MiB | Wall s | Result |
|---|---:|---:|---:|---:|---:|---:|---:|---|
| q36.5-vb-off | +5.25% | +5.83% | +4.278/+3.564 | 9/0 | +0.271371 | 287.0 | 21.02 | REJECT |
| q36.5-vb-mild | +28.73% | +29.49% | +6.087/+5.063 | 0/0 | +0.274578 | 288.1 | 29.25 | REJECT |
| q36.5-vb-gentle | +49.12% | +50.03% | +7.154/+5.878 | 0/0 | +0.322311 | 289.0 | 24.41 | REJECT |

All three reject. Mild/gentle boost remove all weak frames while increasing size substantially and retaining positive CAMBI deltas in all four seconds. Even disabling boost at Q36.5 is larger and has weak frames. This does not establish general behavior for other sources. No preset promotion; do not relax the exact quality or size gates.

## Reproduce
Run the prior Q-scale lab, then:
```sh
python docs/research/research_av1_low_variance_ablation.py --ffmpeg-dir /path/to/pinned/bin --prior /tmp/enc-qscale-out --output /tmp/enc-low-variance-out --clips rush_hour
python -m pytest -q tests/test_av1_low_variance_ablation_report.py
```

[JSON evidence](av1-low-variance-ablation.json) contains normalized metrics, byte counts, parameters, resource measurements, and the full gate decisions. No media committed.
