# AV1 quality research — 60fps, difficult sources & 1 GB cgroup v2 endurance

**Report only; production defaults unchanged.** Coordinated with `#1214`, `#1215`, `#1217`, `#1219`, and `#1220`. Do **not** flip global AV1 defaults or widen `retention_fps` in production code.

![AV1 quality research across difficult synthetic sources and 1 GB cgroup v2 endurance](av1-quality-60fps-difficult-cgroup.svg)

## Setup & Exact Reference Match

- **FFmpeg / SVT-AV1**: pinned production build `n8.1.3-1018-g945159fc5b-20261130` (SHA-256 `3bd3f0fbc19de29dc1ab395ca8539cd4f202d6a95be6a7ff7a8e2ddb966f92da`, `Dockerfile:74-94`), `SVT-AV1 Encoder Lib v4.3.0-152-g5fdf6b2f3`.
- **Observed production fallback reference** (`bot/utils/av1_resolution_preview.py:29,79-81`): `libx265 -preset fast -crf 26`, `pools=2:frame-threads=1:rc-lookahead=14:aq-mode=2:no-sao=1:deblock=-1,-1:strong-intra-smoothing=0`, `720p` (`scale=-2:'trunc(min(720,ih)/2)*2':flags=lanczos`), `yuv420p10le`.
- **Candidate family** (`bot/utils/av1_resolution_preview.py:75-77`): `libsvtav1 -preset 4`, `lp=1:lookahead=8:hierarchical-levels=4:tune=1:qp-scale-compress-strength=3:luminance-qp-bias=10`, `1600x900` (`lanczos`), `yuv420p10le`, testing CRF `43.75`, `40`, and `38.5`.
- **Strict gate** (`bot/utils/av1_full_scout.py:10-213`): file bytes `<= ref`, selected video-packet bytes `<= ref`, exact native frame PTS and geometry/SAR/color continuity, dual VMAF (`vmaf_v0.6.1` + `vmaf_v1.0.16_3d0h`), `float_ssim`, `psnr_y`, `psnr_cb`, `psnr_cr`, zero weak frames (`delta < -2`), zero negative 1-second local windows, and FR CAMBI (`mean_delta <= 0`, `worst_second_delta <= 0`).
- **60fps note**: production `bot/utils/av1_resolution_stage.py:58-62` keeps `retention_fps` restricted to `(24, 25, 30)`. Research scoring normalized 60fps CAMBI geometry keys outside production code without altering `retention_fps`.

## Six-Source Synthetic Quality Matrix

All sources are lawful, deterministic 4-second synthetic clips (not natural footage or production video claims). Recorded summary gate metrics, source stream probes, SHA-256 digests, and per-child `os.wait4` RSS/CPU timings are stored in [av1-quality-60fps-difficult-cgroup.json](av1-quality-60fps-difficult-cgroup.json).

| Source | CRF | File Δ | Video Pkt Δ | Mean VMAF V0 / V1 | Weak V0/V1 | Neg 1s windows | Worst 1s FR CAMBI Δ | Color OK | Strict verdict |
|---|---:|---:|---:|---:|---:|---|---|---|---:|
| `60fps_motion` (`1080p60` bars/grid, H.264 8-bit) | 43.75 | +5.66% | +6.29% | +4.279 / +3.486 | 0/0 | all 0 | +0.177857 | yes | **REJECT** |
| `60fps_motion` | 40 | +69.96% | +71.13% | +5.602 / +4.647 | 0/0 | all 0 | +0.170155 | yes | **REJECT** |
| `60fps_motion` | 38.5 | +102.30% | +103.74% | +5.825 / +4.950 | 0/0 | all 0 | +0.145907 | yes | **REJECT** |
| `fine_texture` (`1080p30` zoneplate, H.264 8-bit) | 40 | +2.17% | +2.31% | +0.173 / +0.072 | 0/0 | all 0 | 0.000000 | yes | **REJECT** (size) |
| `fine_texture` | 38.5 | +17.32% | +17.49% | +0.188 / +0.071 | 0/0 | all 0 | 0.000000 | yes | **REJECT** (size) |
| `dark_gradient` (`1080p24` true 10-bit HEVC SDR) | 43.75 | −47.68% | −39.49% | −0.128 / −0.777 | 0/0 | v0:2, ssim:4, y:4, v1:4 | −0.137263 | no* | **REJECT** |
| `dark_gradient` | 40 | −39.89% | −29.07% | +0.131 / −0.660 | 0/1 | v0:2, ssim:4, y:4, v1:3 | +0.118803 | no* | **REJECT** |
| `dark_gradient` | 38.5 | −36.63% | −24.72% | −0.146 / −1.106 | 0/2 | v0:3, ssim:4, y:4, v1:4 | +0.360101 | no* | **REJECT** |
| `film_grain` (`1080p24` true 10-bit HEVC SDR) | 40 | −39.71% | −31.15% | −1.095 / −0.342 | 3/0 | v0:4, v1:4 | +0.376751 | no* | **REJECT** |
| `film_grain` | 38.5 | −36.15% | −26.65% | −1.101 / −0.367 | 1/0 | v0:4, v1:4 | +0.428466 | no* | **REJECT** |
| `low_bitrate` (`1080p25` ~600 kbps H.264 8-bit) | 40 | −12.59% | −12.01% | +2.498 / +2.159 | 0/0 | ssim:2 | +0.082924 | yes | **REJECT** |
| `low_bitrate` | 38.5 | −0.98% | −0.29% | +3.093 / +2.708 | 0/0 | all 0 | 0.000000 | yes | **PASS sample** |
| `hdr10_true10bit_tagged` (`1080p24` HDR10 PQ/BT.2020) | 40 | −53.55% | −52.51% | +2.785 / +2.381 | 0/0 | ssim:1, cr:1 | 0.000000 | yes | **REJECT** |
| `hdr10_true10bit_tagged` | 38.5 | −51.05% | −49.88% | +2.881 / +2.521 | 0/0 | all 0 | 0.000000 | yes | **PASS sample** |

\*All three true-10-bit HEVC synthetic sources passed decoded low-2-bit residue checks across `(0, 1, 2, 3)`. On `dark_gradient` and `film_grain`, FFmpeg's MP4 muxer omitted `color_transfer`/`color_primaries` when `setparams` was absent, which the continuity check correctly caught fail-closed; **both sources also independently failed strict pixel-quality gates** (`vmaf`/`vmaf_v1` weak frames and/or negative 1s windows and FR CAMBI). An initial untagged HDR10 run also passed all quality/CAMBI checks but failed closed on `color_continuity_ok=false`; adding explicit `setparams=range=tv:color_primaries=bt2020:color_trc=smpte2084:colorspace=bt2020nc` produced the fully tagged `hdr10_true10bit_tagged` row above (`tv / bt2020nc / smpte2084 / bt2020` verified end-to-end).

**HDR qualification boundary:** the tagged HDR10 `Q38.5` result is a numerical pass of this offline code-value metric matrix, not perceptual HDR validation. The two standard VMAF model scores were not independently calibrated or validated for this PQ/BT.2020 fixture. Matching color declarations and 10-bit residue do not by themselves prove HDR display fidelity or preserved mastering/content-light metadata. It remains outside the current production Q38.5 admission scope; require a suitable HDR-specific display/metric comparison, verified metadata and independent natural HDR holdouts before any expansion. The JSON records reported aggregates and gate outcomes, not raw per-frame metrics for independent recalculation.

- **2 PASS / 12 REJECT** across the 14 evaluated cells.
- Like `#1219`, `Q38.5` eliminated borderline `Q40` failures on `low_bitrate` (`1080p25` H.264) and `hdr10_true10bit_tagged` (`1080p24` HDR10), though `low_bitrate` Q38.5 shrunk its file/payload margin to only `−0.98%` / `−0.29%`.
- `60fps_motion` failed **both** size and FR CAMBI at every CRF, and `fine_texture` exceeded reference bytes even at Q40.

## 30s 1080p30 Endurance Under 1,000,000,000 B Cgroup v2

Measured inside Docker `ubuntu:24.04` with `--memory=1000000000 --memory-swap=1000000000 --cpus=2` (900 frames, 30s `testsrc2` 1080p30 source `61,894,996 B`):

| Run | Output bytes | Δ vs x265 ref | Wall (s) | CPU (s) | Throttled | Peak cgroup `memory.peak` | OOM / kill |
|---|---:|---:|---:|---:|---:|---:|---|
| `x265_ref_q26_la14_720p` | 5,239,413 | ref | 45.699 | 90.062 | 301 periods (4.201s) | 356,093,952 B (35.6%) | 0 / 0 |
| `svtav1_p4_h4_q40_900p` | 4,806,161 | −8.27% | 243.460 | 246.203 | 18 periods (0.218s) | 442,093,568 B (44.2%) | 0 / 0 |
| `svtav1_p4_h4_q38_5_900p` | 5,578,769 | +6.48% | 246.176 | 248.236 | 14 periods (0.275s) | 442,654,720 B (44.3%) | 0 / 0 |

Peak per-child RSS in the 4s matrix ranged up to `443,088 KiB` for SVT-AV1 encoding and `554,440 KiB` for `libvmaf` (`vmaf_v0.6.1`, 2 metric workers — consistent with `#1220`, which showed `--metric-workers 1` lowers metric child RSS by ~30–32%).

## Key Blockers & Owner Decisions

1. **Keep production defaults unchanged.** Do not promote SVT-AV1 P4/H4/900p (`Q43.75`, `Q40`, or `Q38.5`) as a default, and do not widen `retention_fps` to `60` in production.
2. **Throughput / size tradeoff on 1080p30**: SVT-AV1 P4 ran **5.33×–5.39× slower** than `x265 fast` on 2 CPUs, and `Q38.5` was **+6.48% larger** than the `x265` reference on the 30s endurance clip.
3. **Co-resident Railway memory not yet tested**: Docker endurance measured FFmpeg alone (`~443 MB` peak cgroup). Full bot + download buffer + aiohttp + `libvmaf` co-residency under a live Railway 1 GB cgroup has not been validated.
4. **Natural-video holdouts required**: All 6 clips are synthetic; independent lawful natural 24/25/30/60fps, dark/grainy, and HDR10 holdouts are needed before expanding even report-only options.
5. **No runtime changes in this PR**: Only report artifacts and a CI-safe integrity test (`tests/test_av1_pr3_research_report.py`) are added.

## Complementary native-25fps evidence

The separate [dark-gradient/fine-grid Q38.5 report](av1-retention-native25-q385-dark-gradient.md) (#1224/#1225) passed its exact narrower native H.264 1080p25 MP4 sample against Q26/LA14, saving 45.21% complete file bytes. Its one-worker metric replay reproduced 34/34 report fields with 27.15% lower local child peak RSS, but elapsed 201.854 s out of 210 s. These are complementary synthetic holdouts and not a reason to broaden the HDR/60fps result, change production defaults, or lower memory-admission safety margins.
