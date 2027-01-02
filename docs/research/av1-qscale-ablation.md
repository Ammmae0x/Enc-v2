# AV1 Q35 temporal quantizer compression: matched natural-footage ablation

**Research only; no preset, production, admission or quality-gate changes.** The actual deployed x265 command confirmed Q26 / LA14 / fast / 720p on 2 January 2027. The prior [anchor study](av1-anchor-ablation.md) linked weak AV1 frames to x265 I/P reference anchors, but did not prove causality. The [official SVT-AV1 v4.3 parameter documentation](https://gitlab.com/AOMediaCodec/SVT-AV1/-/blob/v4.3.0/Docs/Parameters.md) describes temporal QP-scale compression. Test its four supported strengths, holding Q35, P4, LP1, geometry, QM and temporal filtering fixed; no comparator-frame targeting.

![Measured weak counts and file size changes](av1-qscale-ablation.svg)

- Same 100 native 1080p25 frames of Xiph/TUM rush_hour (known tuning clip), range 0–311040635 of the original Y4M, verified SHA-256 `22e2c8f65c36662c88ad48bffe553327be0ffed4b256cda7594645752f4e2bd7`. Lossless source/stage decoded pixel witness, exact PTS and color, equal 720p outputs on original 1080p display. Pinned FFmpeg earlier archive verified; exact binary version above. Both reference and strength=3 output file/packet sizes and every measured metric array match the previous result exactly.
- Two logical CPUs, local encoder child peak RSS via wait4, not whole-container Railway survival. Paired VMAF models, SSIM, PSNR Y/Cb/Cr, full-reference and raw-relative CAMBI, lower-tail and per-second gates, file AND packet limits unchanged.

| Strength | File Δ | Packet Δ | VMAF v0/v1 Δ | Weak v0/v1 | Raw CAMBI peak Δ / worse seconds | RSS MiB | Wall s |
|---:|---:|---:|---:|---:|---:|---:|---:|
| 0 | +33.69% | +34.48% | +7.178/+5.855 | 0/0 | +0.310771/4 | 285.5 | 24.90 |
| 1 | +16.96% | +17.63% | +5.671/+4.660 | 0/0 | +0.287374/4 | 287.2 | 24.41 |
| 2 | +2.78% | +3.34% | +3.949/+3.226 | 10/1 | +0.287845/4 | 286.5 | 24.11 |
| 3 | -4.54% | -4.03% | +2.922/+2.222 | 12/5 | +0.321032/4 | 285.8 | 22.44 |

All four candidates **REJECT**. Strength 0 or 1 eliminates all weak frames on this clip, but raises file/packet size materially and still worsens banding in all four seconds. Strength 3 is smaller but fails both weak-frame and banding gates; 2 is larger and still weak. The quantizer trade-off is real on this controlled source, not a universal prescription. No new independent holdout is justified without a candidate clearing strict gates. Next: separate source-scoped rate control and banding mitigation, independently test any viable settings.

## Reproduce

```sh
python docs/research/research_av1_qscale_ablation.py --ffmpeg-dir /path/to/pinned/bin --output /tmp/qscale --strengths 3 0 1 2 --inputs /path/to/rush_hour.y4m
python -m pytest -q tests/test_av1_qscale_ablation_report.py
```

The compact [JSON evidence](av1-qscale-ablation.json) includes exact frame metrics, size and clocks witness, per-gate decision, command options and resource measurements. The regression replays all four decisions. No source media committed.
