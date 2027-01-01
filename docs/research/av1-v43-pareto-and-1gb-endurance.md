# SVT-AV1 v4.3.0 Pareto Research, 12k Durability Soak & 1 GB Endurance

> **Report-only artifact.** Production defaults (`libx265`) and source-authentication defaults remain unchanged.

## 1. Environment & Methodology

- **Pinned FFmpeg**: `ffmpeg-n8.1.3-1018-g945159fc5b-20261130` (libvmaf, xpsnr, ssim, psnr, **SVT-AV1 v4.3.0-152-g5fdf6b2f3**, **x265 4.3+115-217c4f9b**).
- **Production x265 reference**: `libx265 -preset fast -crf 26`, `pools=2:frame-threads=1:rc-lookahead=14:aq-mode=2:no-sao=1:deblock=-1,-1:strong-intra-smoothing=0`, `yuv420p10le`, `g=4*fps`, `hqdn3d=1.2:1.2:4:4`, 720p height cap (`lanczos`). Cross-checked against PR #1249; no live owner logs were supplied in this session.
- **Important tool findings**:
  - **`hbd-mds=1`** segfaults (`rc=-11`) on pinned SVT-AV1 v4.3.0 and was never used.
  - **FFmpeg 8.1 `xpsnr` 10-bit bug**: On `yuv420p10le` non-mod-16 widths (e.g. `1718x720`), `xpsnr` emits corrupted Y scores (`2.01 dB` vs PSNR `44.36 dB`). All `xpsnr` measurements below run on `format=yuv420p`, while VMAF, VMAF NEG, CAMBI, SSIM, and PSNR stay in 10-bit `yuv420p10le`.
- **Synthetic fixture disclosure**: `screenrec_code_60` (1080p60 scrolling code + subtle dark `10..44` gradient) is deterministically generated. All other 11 clips are CC-BY / CC-BY-SA Blender Open Movies (`hero_2d`, `coffee_run`, `caminandes`, `spring`, `charge_4k`, `tears_of_steel_1080p` + derived `tos_lowbr_holdout`).
- **HDR10 gap**: No natural CC-BY HDR10 clip with MDCV/CLL SEI was acquired in this run; SDR VMAF/NEG/CAMBI claims must NOT be generalized to HDR10.

- **Interpretation:** the six screening criteria do not include CAMBI, per-window non-regression, exact presentation timestamps, or color-tag preservation. The CAMBI feature was run without explicit full-reference mode. These are exploratory candidates, not passes under Enc-v2's strict gate (do not promote a production preset from these tables).
- **Reproduction safety:** use an isolated throwaway checkout/container with no production bot credentials or database configuration; the lab harnesses require `ENCV2_LAB_ONLY=1` and dedicated disposable MongoDB endpoints. Never run the MongoDB `failCommand` probe against a shared or production server. The AV1 benchmark requires the external clip manifest and lossless reference fixtures, which are not bundled.

## 2. SVT-AV1 v4.3.0 Equal-Geometry Pareto Summary (720p vs x265 fast CRF 26)

![SVT-AV1 v4.3.0 Pareto vs x265 fast CRF 26](av1-v43-pareto.svg)

| Clip | Split | x265 kbps | AV1 `qmtf_nodn` CRF38 kbps | Size Δ | VMAF Δ | p05 Δ | min Δ | NEG Δ | CAMBI max (x265 → AV1) | SSIM Δ | XPSNR Δ | RSS MiB |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `caminandes_tune` | tune | 794.9 | 706.8 | **-11.1%** | +1.71 | +2.61 | +2.06 | +2.04 | 0.26 → 0.26 | +0.0038 | +1.03 | 389.4 |
| `coffee_run_tune` | tune | 1068.3 | 905.6 | **-15.2%** | +2.15 | +4.34 | +2.16 | +2.82 | 3.16 → 2.80 | +0.0032 | +3.00 | 464.9 |
| `hero_2d_tune` | tune | 840.3 | 727.3 | **-13.4%** | +2.45 | +4.20 | +5.73 | +2.19 | 1.35 → 1.24 | +0.0020 | +1.04 | 379.2 |
| `screenrec_code_60` | tune | 465.6 | 424.9 | **-8.7%** | +4.52 | +6.13 | +5.26 | +5.49 | 4.04 → 5.02 | +0.0168 | +6.78 | 492.7 |
| `spring_tune` | tune | 573.5 | 505.7 | **-11.8%** | +4.14 | +6.61 | +7.95 | +3.79 | 0.15 → 0.21 | +0.0035 | +1.38 | 454.4 |
| `tos_dark_tune` | tune | 845.1 | 650.0 | **-23.1%** | +2.82 | +5.49 | +5.03 | +2.76 | 0.78 → 0.81 | +0.0027 | +0.83 | 462.2 |
| `tos_faces_tune` | tune | 542.2 | 386.0 | **-28.8%** | +1.32 | +0.16 | -1.13 | +1.01 | 0.77 → 0.84 | +0.0012 | +0.49 | 445.3 |
| `charge_4k_holdout` | holdout | 1170.3 | 942.1 | **-19.5%** | +4.15 | +4.24 | +4.67 | +3.87 | 3.16 → 2.76 | +0.0029 | +1.73 | 453.0 |
| `hero_2d_holdout` | holdout | 615.4 | 476.5 | **-22.6%** | +1.47 | +2.16 | +1.66 | +1.65 | 1.90 → 1.89 | +0.0015 | +1.31 | 451.8 |
| `spring_holdout` | holdout | 1231.6 | 1013.5 | **-17.7%** | +5.41 | +5.03 | +5.04 | +4.85 | 5.82 → 4.93 | +0.0037 | +1.42 | 451.3 |
| `tos_lowbr_holdout` | holdout | 2099.9 | 1733.3 | **-17.5%** | +4.30 | +7.41 | +8.53 | +4.27 | 0.25 → 0.23 | +0.0063 | +1.16 | 488.8 |
| `tos_vfx_holdout` | holdout | 2018.3 | 1749.8 | **-13.3%** | +2.01 | +2.32 | +0.55 | +2.08 | 0.28 → 0.37 | +0.0059 | +0.65 | 472.5 |

### Largest Verified Bitrate Savings Passing All 6 Quality Gates (VMAF, p05, min, NEG, SSIM, XPSNR)

| Clip | Split | Winning Candidate | x265 → AV1 kbps | Size Δ | VMAF Δ | min Δ | CAMBI max Δ |
|---|---|---|---:|---:|---:|---:|---:|
| `caminandes_tune` | tune | `v43_qmtf_nodn_p4_lp2_c42` | 794.9 → 547.1 | **-31.2%** | +0.41 | +0.85 | +0.01 |
| `charge_4k_holdout` | holdout | `v43_qmtf_nodn_p4_lp2_c42` | 1170.3 → 730.0 | **-37.6%** | +2.04 | +1.96 | -0.38 |
| `coffee_run_tune` | tune | `v43_qmtf_nodn_p4_lp2_c42` | 1068.3 → 715.6 | **-33.0%** | +1.43 | +0.53 | -0.33 |
| `hero_2d_holdout` | holdout | `v43_qmtf_nodn_p4_lp2_c38` | 615.4 → 476.5 | **-22.6%** | +1.47 | +1.66 | -0.00 |
| `hero_2d_tune` | tune | `v43_nodn_p4_c40` | 840.3 → 647.0 | **-23.0%** | +2.02 | +4.95 | -0.11 |
| `screenrec_code_60` | tune | `v43_qmtf_nodn_p4_lp2_c38` | 465.6 → 424.9 | **-8.7%** | +4.52 | +5.26 | +0.98 |
| `spring_holdout` | holdout | `v43_qmtf_nodn_p4_lp2_c38` | 1231.6 → 1013.5 | **-17.7%** | +5.41 | +5.04 | -0.89 |
| `spring_tune` | tune | `v43_qmtf_nodn_p4_lp2_c38` | 573.5 → 505.7 | **-11.8%** | +4.14 | +7.95 | +0.05 |
| `tos_dark_tune` | tune | `v43_qmtf_nodn_p4_lp2_c38` | 845.1 → 650.0 | **-23.1%** | +2.82 | +5.03 | +0.03 |
| `tos_faces_tune` | tune | `v43_qmtf_nodn_p4_lp2_c34` | 542.2 → 502.0 | **-7.4%** | +2.25 | +0.64 | +0.09 |
| `tos_lowbr_holdout` | holdout | `v43_qmtf_nodn_p4_lp2_c42` | 2099.9 → 1328.4 | **-36.7%** | +1.31 | +4.63 | +0.02 |
| `tos_vfx_holdout` | holdout | `v43_qmtf_nodn_p4_lp2_c38` | 2018.3 → 1749.8 | **-13.3%** | +2.01 | +0.55 | +0.10 |

### Native 858p Resolution Retention Check (vs 720p x265 Reference)

| Clip | Candidate | kbps | Size Δ vs 720p x265 | VMAF (native 858p ref) | p05 | min | CAMBI max | XPSNR | RSS MiB |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|
| `hero_2d_holdout` | `v43_qmtf_nodn_p4_lp2_c38_nat858` | 582.1 | -5.4% | 97.12 | 94.36 | 92.65 | 1.91 | 42.40 | 589.5 |
| `hero_2d_holdout` | `v43_qmtf_nodn_p4_lp2_c42_nat858` | 457.4 | -25.7% | 96.57 | 93.63 | 91.49 | 2.00 | 41.62 | 574.2 |
| `spring_holdout` | `v43_qmtf_nodn_p4_lp2_c38_nat858` | 1280.0 | +3.9% | 93.08 | 87.84 | 86.19 | 5.37 | 39.98 | 601.1 |
| `spring_holdout` | `v43_qmtf_nodn_p4_lp2_c42_nat858` | 1002.9 | -18.6% | 89.79 | 82.55 | 81.48 | 5.36 | 39.00 | 627.7 |

## 3. Single-Factor Screen & Rejected Candidates (`hero_2d_tune` + Live Action)

- **Key breakthrough — Drop `hqdn3d=1.2:1.2:4:4` for SVT-AV1**: On `hero_2d_tune`, removing `hqdn3d` gained **+0.56 VMAF, +0.62 NEG, +0.71 dB XPSNR** at CRF 30 (`+1.7%` bitrate) and **+0.58 VMAF, +0.56 NEG, +0.45 dB XPSNR** at CRF 36 (`+0.7%` bitrate).
- **Key breakthrough — `enable-qm=1:qm-min=2:qm-max=15:chroma-qm-min=8:enable-tf=2`**: On `tos_lowbr_holdout` (550k recompressed H.264), plain `nodn` CRF 36 suffered a `min`-frame dip (`78.13` vs x265 `78.14`), whereas `qmtf_nodn` CRF 38 **saved -17.5% bitrate AND raised `min` to `86.67` (+8.53 vs x265!)**.
- **`lp=2` vs `lp=1`**: Matching rounded bitrate and metrics (`1187.9k`, `VMAF=96.31`, `NEG=94.56`, `SSIM=0.9966`); no bitstream hash witness on `hero_2d_tune`, **`2.23x` faster** on 4 vCPU (`13.0s` vs `29.1s`) and a `1.40x` higher normalized realtime rate inside 2 vCPU cgroup (`75.6s` for 15s vs `141.6s` for 20s; different segment lengths, not a matched speed comparison); peak RSS increased `+77..79 MiB` (still `~425 MiB` headroom in 1 GB cgroup).
- **Rejected candidates**:
  - **`tune=5` (VMAF tune)**: Textbook VMAF gaming — inflated `VMAF=99.30 (+2.99)` while `NEG=94.86 (+0.30 only)` and `XPSNR=40.90 (-0.17 dB)` at `+8.5%` bitrate.
  - **`tune=4` (MS-SSIM)**: Bloated `+32.5%` bitrate (`1,574.1k`) for `-0.04 VMAF`.
  - **`enable-overlays=1`**: `+82 MiB` RSS spike (`373 -> 455 MiB`) for `+0.01 VMAF`.
  - **`ac-bias=1.5 + variance-boost` (`psy_nodn`)**: Bloated live action (`tos_faces_tune` `+25.2%`, `tos_dark_tune` `+29.6%` vs x265) and worsened `screenrec_code_60` `CAMBI` (`4.60/5.93` vs x265 `3.58/4.04`).
  - **`preset=5`**: Bloated `+9.2%..+11.4%` bitrate vs `preset=4` for flat VMAF.
  - **`film-grain=8` on 2D art**: Zeroed `CAMBI` (`0.00/0.00`) but slowed `+68%` and lowered `SSIM` (`0.9971 -> 0.9947`) / `XPSNR` (`41.78 -> 41.19 dB`).
  - **Caveat — `screenrec_code_60` dark gradient**: AV1 beat x265 by **`+6.78 dB XPSNR`** and **`-8.7%` bitrate**, yet **`CAMBI` rose from `3.58/4.04` to `4.06/5.02`**. Keep x265 conservative fallback for synthetic screen recordings with smooth dark gradients until banding-safe grain/AQ is verified.

## 4. Full-Stack 1 GB / 2 vCPU cgroup v2 Endurance (Fedora 42 / Python 3.13.13)

![Full-Stack 1 GB cgroup v2 Peak Memory](cgroup-1gb-peak-memory.svg)

- **Hard limits**: `memory.max=999997440`, `memory.swap.max=0`, `cpu.max=200000 100000`, `cgroup_psi_exists=False` (no PSI on host kernel).
- **Scope:** Phases A–F checkpointed successfully; Phase G's governor probe did not complete (`ImportError: host_resources`). The eight measured short phases establish bounded results only, not whole-film endurance or successful governor admission. The repaired harness records a Phase G probe failure rather than calling it a pass; it has not been rerun.
- **Result (A–F checkpoints)**: `908` HTTP 200 / `0` errors, `231` SSE events, **`oom=0`**, **`oom_kill=0`**, constant `fd_count=19`, `0` leaked FFmpeg PIDs.
- **Speed caution**: On 2 vCPU, `x265 fast` encoded 45s in `119.0s` (`0.378x` realtime); SVT-AV1 P4 `lp=1` encoded 20s in `141.6s` (`0.141x` realtime, `2.68x` slower); `lp=2` encoded 15s in `75.6s` (`0.198x` realtime, approximately `1.91x` slower on the unmatched short samples). A linear projection would be ~10–15 hours for a 2–3 hour movie at P4 `lp=2`, not a measured full-length encode — keep production default `libx265` until owner approves wall-time vs compression tradeoff and longer continuous multi-hour runs complete.

## 5. Real MongoDB 7.0.50 + SQLite WAL 12,050-Job Soak & Failure Injection

- **Restart integrity**: Expected `12035` → Restored `12035` via `mongo_blob.decode_mongo_field` (**`lost_jobs=0`**, **`resurrected_cancelled_jobs=0`**, **`unexpected_extra_jobs=0`**, **`receipts_surviving_restart=5/5`**, **`duplicates_rejected=20/20`**, **`lock_order_violations=0`**).
- **Fault injection**: MongoDB `failCommand` (`closeConnection: True`) → `QueueWriteUnknown (outcome=unknown)` → reconciled & re-saved (`mongo_ambig_resave_ok=True`). Injected `sqlite3.OperationalError` on `db_utils.save2db_lcl` did not abort `save2db` while MongoDB remained primary.
- **Resources & latency**: `sqlite_journal_mode=wal`, `seed_save_ms=524.9 ms`, `backup_valid=True` (`6334.4 ms` off-loop), `fd_delta=0` (`16 -> 16`), heap `27.57 MiB` (peak `30.79 MiB`), RSS `184.8 MiB`, SSE `fast=7` / `slow=7`.
- **Known remaining gap**: `history_utils.MAX_SEEN_UNIQUE_IDS=5000` evicts oldest completed dedup IDs beyond 5,000 (active queue retains all 12,000+).

## 6. Why Defaults Stay Unchanged & Next Rollout Gates

1. **Keep `libx265` as default** until: (a) continuous 30–120 min SVT-AV1 P4 `qmtf_nodn` runs validate no mid-film scene-change/grain drift, (b) natural HDR10 clips with MDCV/CLL SEI are benchmarked separately, and (c) dark-gradient banding on screen recordings (`CAMBI +0.98`) is solved.
2. **Promising opt-in experiment**: `preset=4, crf=38, lp=1 (or lp=2 with exclusive stage), lookahead=8:hierarchical-levels=4:enable-qm=1:qm-min=2:qm-max=15:chroma-qm-min=8:enable-tf=2`, **without `hqdn3d`**, scoped to natural/CGI/2D SDR footage.
