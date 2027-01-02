# AV1 Q35 quantization matrix floor ablation

**Report only.** Same known rush_hour 100-frame tuning source, equal 720p geometry, 1080p display, pinned FFmpeg/SVT-AV1 v4.3.0 and paired x265 Q26/LA14 fast reference. Change only the matrix floor at fixed Q35, P4 LP1, TF2, Q-scale strength 3, or disable QM. The [SVT-AV1 parameter documentation](https://gitlab.com/AOMediaCodec/SVT-AV1/-/blob/v4.3.0/Docs/Parameters.md) describes the matrix-level bounds. Rechecked exact source/stage hashes, 100 pixel and presentation-clock witnesses, and bit-identical reference scores.

![Measured size and weak-frame results](av1-qm-floor-ablation.svg)

| Variant | File Δ | Packet Δ | Weak v0/v1 | Raw CAMBI peak Δ | Peak encoder RSS MiB | Wall s | Result |
|---|---:|---:|---:|---:|---:|---:|---|
| QM min2 (prior) | -4.54% | -4.03% | 12/5 | +0.321032 | 285.8 | 22.44 | REJECT |
| q35-qm-min6 | -4.34% | -3.84% | 12/4 | +0.264463 | 284.7 | 19.61 | REJECT |
| q35-qm-min10 | -3.77% | -3.26% | 11/4 | +0.231734 | 286.9 | 19.27 | REJECT |
| q35-qm-disabled | -4.82% | -4.32% | 12/5 | +0.265271 | 284.2 | 18.34 | REJECT |

Every candidate saves bytes versus x265 but fails quality: all four seconds have worse raw and full-reference CAMBI; weak frames cluster exclusively on the reference's 21 I/P frames (79 B frames). Raising the floor to 10 reduces the weak-frame count only from 12/5 to 11/4 and increases size versus min2. Disabling QM is not a cure. These four-second tuning data do not establish generalization or co-resident 1 GB endurance; no preset promotion.

## Reproduce
Run the prior [Q-scale lab](av1-qscale-ablation.md), then:

```sh
python docs/research/research_av1_qm_floor_ablation.py --ffmpeg-dir /path/to/pinned/bin --prior /tmp/enc-qscale-out --output /tmp/enc-qm-floor-out --clips rush_hour
python -m pytest -q tests/test_av1_qm_floor_ablation_report.py
```

[JSON evidence](av1-qm-floor-ablation.json), including all individual frame metrics and gate decisions. No source media committed.
