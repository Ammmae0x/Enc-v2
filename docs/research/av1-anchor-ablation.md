# Q35 AV1: reference-anchor weak frames and a temporal-filter/preprocessing ablation

**Report only; no runtime preset, admission or quality-gate changes.** Equal-geometry [#1284](av1-equal-geometry.md) showed 0/7 strict passes. The next question is why some frames regress when average VMAF improves.

![Actual frame-by-frame baseline VMAF deltas and reference I/P locations](av1-anchor-ablation.svg)

## A measurable pattern, not a causal claim

On the three real 25fps Q35 baselines, exact ffprobe decoded frame timestamps were 0…356400 in 1/90000 time base. The x265 reference has 21 I/P anchor frames and 79 B frames in each exact 100-frame sample. Weak means paired VMAF candidate minus reference < −2, using the unchanged strict gate.

| Source | Reference I/P frames | Weak v0 at I/P (all weak) | Weak v1 at I/P (all weak) | Mean v0 delta I/P / B |
|---|---:|---:|---:|---:|
| tractor | 21 | 3/3 | 0/0 | -0.653 / +5.048 |
| station2 | 21 | 1/1 | 2/4 | +1.330 / +4.017 |
| rush_hour | 21 | 12/12 | 5/5 | -2.407 / +4.338 |

All 16/16 primary weak frames and 7/9 secondary weak frames occur at reference I/P locations across these three Q35 baselines. The x265 anchors have higher reference VMAF, while the candidate is more uniform; this accounts for a strong association, not a proof that SVT TF or GOP alignment causes the deficit. Never tune to exact comparator-frame indices or change/relax the reference gate just to improve the pass rate.

## Factorial method

- Same exact pinned FFmpeg/SVT build, native source and lossless stages used in #1284. We rechecked source/stage digests, exact 100 frame hashes and source clock, verified file and packet counts, and remeasured the x265 metric arrays identically before each source's trials. Common 1080p display / two equal 720p rasters, same original color/cadence proof, VMAF v0/v1, SSIM, Y/Cb/Cr PSNR, FR and relative CAMBI; file and video packet limits unchanged.
- Q35 P4 LP1 with the prior QM variant fixed. For each already-known tuning source tractor and rush_hour: 2×2 ablation on no denoise vs reference matched Lanczos + hqdn3d=1.2:1.2:4:4, and enable-tf=2 vs enable-tf=0. Baseline no-denoise TF2 from #1284. Station2 is baseline-only for the anchor witness, not a new factorial trial. Rush_hour was the independent #1284 holdout but is now a known tuning clip. No new unseen holdout because all variants failed.
- Linux two-CPU affinity, child process wait4 peak RSS, not full Railway aggregate cgroup survival. No raw footage was committed.

## Measured outcomes

| Source / candidate | File Δ | VMAF v0/v1 Δ | Weak v0/v1 | Raw peak CAMBI Δ / positive seconds | RSS MiB | Wall s | Result |
|---|---:|---:|---:|---:|---:|---:|---|
| tractor / baseline | +0.70% | +3.851/+2.424 | 3/0 | -0.007784 / 4 | 293.4 | 32.49 | REJECT |
| tractor / matched-denoise-tf2 | -0.78% | +3.226/+1.732 | 6/1 | -0.002454 / 4 | 295.9 | 33.36 | REJECT |
| tractor / no-denoise-tf0 | +4.35% | +3.777/+2.585 | 5/0 | -0.007563 / 4 | 254.4 | 29.60 | REJECT |
| tractor / matched-denoise-tf0 | +2.99% | +3.095/+1.668 | 9/3 | -0.003621 / 4 | 261.5 | 30.93 | REJECT |
| station2 / baseline | -40.28% | +3.453/+1.065 | 1/4 | -0.000371 / 4 | 290.6 | 28.64 | REJECT |
| rush_hour / baseline | -4.54% | +2.922/+2.222 | 12/5 | +0.321032 / 4 | 285.2 | 26.09 | REJECT |
| rush_hour / matched-denoise-tf2 | -7.78% | +1.675/+0.860 | 18/13 | +0.285958 / 4 | 287.3 | 22.56 | REJECT |
| rush_hour / no-denoise-tf0 | +0.71% | +3.143/+2.132 | 11/8 | +0.235774 / 4 | 246.4 | 24.58 | REJECT |
| rush_hour / matched-denoise-tf0 | -4.06% | +1.958/+0.939 | 17/13 | +0.292454 / 4 | 249.3 | 25.28 | REJECT |

All six new ablation variants reject, as do all three existing baselines. Matched denoise improves size slightly (tractor goes +0.70% to −0.78%; rush_hour −4.54% to −7.78%) while worsening weak-frame counts and quality margins. Disabling TF reduces local peak RSS ~39.0 MiB tractor / ~38.8 MiB rush_hour without denoise, but increases output bytes above x265 and fails quality. Matched denoise + TF0 also fails. All variants still show worsening raw CAMBI in all four seconds. No global preprocessing or TF change qualifies.

Next work should investigate genuine tail-quality and banding preservation with source-scoped settings, not target comparator-frame positions. Existing x265 defaults remain unchanged.

## Reproduce

First run the exact Q35 setup in [equal-geometry study](av1-equal-geometry.md) and retain the local output directory. Then:

```sh
python3 docs/research/research_av1_anchor_ablation.py --ffmpeg-dir /path/to/pinned/bin --prior /tmp/equal-q35 --output /tmp/anchor-q35 --clips tractor rush_hour
python3 docs/research/build_av1_anchor_ablation_report.py --prior /tmp/equal-q35 --factorial /tmp/anchor-q35 --ffprobe /path/to/pinned/bin/ffprobe --output docs/research
python3 -m pytest -q tests/test_av1_anchor_ablation_report.py
```

[JSON evidence](av1-anchor-ablation.json) records all normalized measured frame arrays, reference frame types, exact bytes, per-trial gates, anchor witness and child resource usage. Test replays all nine outcomes without network or FFmpeg.
