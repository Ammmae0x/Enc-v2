# Equal-geometry natural-footage AV1 vs x265: strict quality proof

**Report only. No production presets, admission rules, or codec defaults changed.**
Earlier 900p AV1 trials reduced size but failed natural-footage weak-frame or relative CAMBI checks. This experiment isolates equal 720p geometry, tests a lower CRF, and scores the original 1080p display instead of hiding lost source detail.

![Measured equal-geometry comparison](av1-equal-geometry.svg)

## Provenance and method

- Native video-only 1920×1080 25 fps BT.709 8-bit 4:2:0 sequences from [Xiph/TUM](https://media.xiph.org/video/derf/) and the [1080p source readme](https://media.xiph.org/video/derf/ftp.ldv.e-technik.tu-muenchen.de/pub/test_sequences/1080p/ReadMe_1080p.txt), which declares no copyright/use restrictions. HTTP206 exact range 0–311040635 (311,040,636 bytes) verified, 100 frames per sample. No raw media committed.
- Exact production-pinned FFmpeg n8.1.3-1018-g945159fc5b-20261130, archive checksum verified, SVT-AV1 4.3.0-152. Two logical CPU affinity, Linux child RSS via wait4. No real 1GB cgroup or co-resident bot validation.
- Raw→lossless x264 QP0 wrapper→FFV1 stage: independently verified all 100 SHA-256 frame witnesses. Native MP4 rational clock exact at every frame, original BT.709 metadata intact, 1280×720 10-bit HEVC and AV1 profiles checked.
- Reference x265 fast CRF26/LA14 with hqdn3d=1.2:1.2:4:4 and the existing two-filter-thread native reference recipe. Candidate AV1 P4 LP1, no denoise, 720p Lanczos and QM/TF experiment (enable-qm=1:qm-min=2:qm-max=15:chroma-qm-min=8:enable-tf=2). Both outputs measured against the same original 1080p canvas, explicit CAMBI geometry 1280×720 for BOTH, dual VMAF models, SSIM, Y/Cb/Cr PSNR, strict weak-frame and per-second gates, FR/relative CAMBI, file AND packet byte limits. No runtime 900p retention eligibility invoked or altered.
- Tractor and station2 are previously studied tuning clips. Q38.5 and Q40.5 were measured first; Q35 was then predeclared for both tuning clips and an independent rush_hour holdout before viewing any Q35 outcome. A holdout is not evidence of generalization beyond its four seconds.

| Clip | SHA-256 of first 100 raw frames |
|---|---|
| [tractor](https://media.xiph.org/video/derf/y4m/tractor_1080p25.y4m) | `2806d862f4dd48fc2f5c74848ff077ebe0489f19bcea738981cb2f6f018a6ece` |
| [station2](https://media.xiph.org/video/derf/y4m/station2_1080p25.y4m) | `05d8d2c45d5ada2a181ec9e5cd2cef75acd2b70d2a3fd6413b71aa79ddbeb127` |
| [rush_hour](https://media.xiph.org/video/derf/y4m/rush_hour_1080p25.y4m) | `22e2c8f65c36662c88ad48bffe553327be0ffed4b256cda7594645752f4e2bd7` |

## Results

| Source / candidate | File Δ | Packet Δ | VMAF v0/v1 Δ | Weak v0/v1 | FR CAMBI | Raw peak Δ / positive seconds | Child RSS MiB | Encode s | Strict result |
|---|---:|---:|---:|---:|---|---:|---:|---:|---|
| tractor / q35-qmtf | +0.70% | +0.94% | +3.851/+2.424 | 3/0 | passed | -0.007784 / 4 | 293.4 | 32.49 | REJECT |
| tractor / q38.5-qmtf | -22.34% | -22.18% | +0.536/+0.267 | 18/13 | passed | -0.010776 / 4 | 294.9 | 34.80 | REJECT |
| tractor / q40.5-qmtf | -32.99% | -32.86% | -1.561/-1.162 | 33/26 | passed | +0.013633 / 4 | 293.2 | 35.84 | REJECT |
| station2 / q35-qmtf | -40.28% | -39.96% | +3.453/+1.065 | 1/4 | rejected | -0.000371 / 4 | 290.6 | 28.64 | REJECT |
| station2 / q38.5-qmtf | -51.83% | -51.63% | +1.423/-0.687 | 3/9 | rejected | -0.000225 / 4 | 292.1 | 26.05 | REJECT |
| station2 / q40.5-qmtf | -58.34% | -58.20% | -0.170/-2.139 | 14/43 | rejected | +0.000734 / 4 | 291.7 | 27.07 | REJECT |
| rush_hour / q35-qmtf | -4.54% | -4.03% | +2.922/+2.222 | 12/5 | rejected | +0.321032 / 4 | 285.2 | 26.09 | REJECT |

**0/7 strict sample passes.** No quality or compression gate relaxed. A negative mean, individual weak frame, one-second loss, positive CAMBI, or file/packet growth is a rejection even when other results improve.

## Interpretation

- Tractor Q35 recovers much of the average fidelity (+3.85/+2.42 VMAF), but is 0.70% larger than x265, has three weak primary frames and four worsening raw CAMBI seconds. Q38.5 and Q40.5 shrink more but worsen the weak-frame distribution and one-second fidelity. Smaller raster is not a shortcut to passing strict quality.
- Station2 Q35 saves 40.28% file bytes with positive averages, but still has 1/4 weak frames and four worsening full-reference/raw CAMBI seconds. Q38.5/Q40.5 have larger savings but additional quality loss.
- The fixed independent rush_hour Q35 saves 4.54% bytes and improves both average VMAF models (+2.92/+2.22), SSIM and Y/Cb/Cr PSNR. Yet 12/5 weak frames, all four positive CAMBI windows and +0.321032 raw CAMBI peak reject it. The negative local evidence matters even when the averages look excellent.
- 720p AV1 P4 LP1 child peak RSS 285–295 MiB across these clips vs approximately 395–400 MiB for the earlier 900p natural samples. This is a local encoder-process observation, not a Railway aggregate or guaranteed deployment result. Current x265 default stays unchanged. Continue source-scoped work on weak-frame and banding mechanisms rather than selecting the smallest candidate.

## Reproduce

Use the exact archive checksum in the JSON and raw SHA-256s in this report. Download only the documented first 100 frames, check HTTP206 and exact byte range. From the repo root (Linux, isolated research only):

```sh
python3 docs/research/research_av1_equal_geometry.py --ffmpeg-dir /path/to/pinned/bin --output /tmp/equal-initial --crfs 38.5 40.5 --inputs /path/tractor.y4m /path/station2.y4m
python3 docs/research/research_av1_equal_geometry.py --ffmpeg-dir /path/to/pinned/bin --output /tmp/equal-q35 --crfs 35 --inputs /path/tractor.y4m /path/station2.y4m /path/rush_hour.y4m
python3 docs/research/build_av1_equal_geometry_report.py --runs /tmp/equal-initial /tmp/equal-q35 --output docs/research
python3 -m pytest -q tests/test_av1_equal_geometry_report.py
```

[JSON evidence](av1-equal-geometry.json) stores the actual frame arrays, exact bytes, source and stage digests, reference and candidate child RSS and elapsed time, SVT options, and strict decision for every trial. Regression test replays seven measured metric sets offline. No claim of subjective visible banding from small estimator deltas or full-length quality.
