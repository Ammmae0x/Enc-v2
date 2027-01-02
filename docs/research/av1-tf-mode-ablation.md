# AV1 Q35 temporal filtering mode ablation

**Report only.** Fixed Q35, P4 LP1, QMmin2 and quantizer scale strength 3 on the same known rush_hour natural footage from the [matrix experiment](av1-qm-floor-ablation.md). Vary only enable-tf 0, 1 and compare with the earlier 2 result; equal 720p geometry, 1080p display, 100 exact native 25fps frames and identical remeasured x265 Q26/LA14 reference.

![Measured temporal filtering tradeoff](av1-tf-mode-ablation.svg)

| Variant | File Δ | Packet Δ | Weak v0/v1 | Raw CAMBI peak Δ | Encoder RSS MiB | Wall s | Result |
|---|---:|---:|---:|---:|---:|---:|---:|---|
| TF2 (prior) | -4.54% | -4.03% | 12/5 | +0.321032 | 285.8 | 22.44 | REJECT |
| q35-tf-off | +0.71% | +1.26% | 11/8 | +0.235774 | 246.4 | 19.98 | REJECT |
| q35-tf-on | -9.31% | -8.84% | 14/7 | +0.243343 | 287.4 | 18.53 | REJECT |

Disabling temporal filtering lowered local encoder-child peak RSS by about 39.5 MiB relative to TF2 but did not meet compression or quality gates. TF1 saves more bytes, yet has more weak frames than TF2. Both worsen raw and full-reference CAMBI in every second. No candidate cleared all gates; do not promote. These are four-second known tuning samples, not evidence for independent holdouts or co-resident 1 GB stability.

## Reproduce
Run the prior [Q-scale lab](av1-qscale-ablation.md), then:

```sh
python docs/research/research_av1_tf_mode_ablation.py --ffmpeg-dir /path/to/pinned/bin --prior /tmp/enc-qscale-out --output /tmp/enc-tf-mode-out --clips rush_hour
python -m pytest -q tests/test_av1_tf_mode_ablation_report.py
```

[JSON evidence](av1-tf-mode-ablation.json) includes all per-frame measurements and strict gate outcomes. No source media committed.
