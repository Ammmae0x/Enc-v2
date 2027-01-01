# Real-Footage AV1 Research, Full-Stack 1 GB Endurance, and Real-Mongo Durability Failure Injection

> **Report-only artifact.** Production defaults (`DEFAULT_RETENTION_PROFILE = "q43.75"`, `DEFAULT_RETENTION_REFERENCE = "q28-la12"`, `retention_fps = (24, 25, 30)`) are **unchanged**. No universal preset is proposed and no silent rollout is performed.

## Executive Summary

- **No owner live logs were provided.** The paired production reference matches `bot/utils/av1_resolution_preview.py:29,79-81` (`q26-la14`: `libx265 -preset fast -crf 26`, `pools=2:frame-threads=1:rc-lookahead=14:aq-mode=2:no-sao=1:deblock=-1,-1:strong-intra-smoothing=0`, `scale=-2:'trunc(min(720,ih)/2)*2':flags=lanczos,hqdn3d=1.2:1.2:4:4`, `yuv420p10le`, `g=4*fps`).
- **AV1 quality/compression matrix (70 short-clip evaluations across 16 open-licensed clips + continuous 10-minute trial)**:
  - **SDR Tune split**: **3 PASS / 50 REJECT** across 53 trials (10 clips). Passing candidates are strictly source-specific:
    - `tos_dark_24` (live-action dark): `p4_900_q41_vb2` — file `-3.80%`, pkt `-3.17%`, `v0=+1.978`, `v1=+2.560`, `CAMBI <= 0`, `2.76×` vs x265, `312.4 MiB` RSS.
    - `sintel_true10_24` (native 10-bit CGI master): `p4_900_q48_vb2` (`-4.01%` file, `-3.10%` pkt, `v0=+3.596`, `v1=+5.517`, `cambi=-0.0217`, `3.07×`, `176.5 MiB` RSS) and `p4_900_q49_vb2` (`-9.05%` file, `-8.22%` pkt, `v0=+3.272`, `v1=+5.133`, `cambi=-0.0205`, `3.51×`, `177.0 MiB` RSS). At `CRF 50`, 2 weak frames triggered rejection.
  - **SDR Independent Holdout split (never tuned on)**: **0 PASS / 13 REJECT** across 5 unseen clips (`bbb_holdout_60`, `park_joy_holdout_50`, `pedestrian_lowbitrate_25`, `sunflower_holdout_25`, `tos_vfx_holdout_24`), proving that passing parameters do **not** generalize into a universal preset.
  - **HDR10 Separate Track**: **0 PASS / 4 REJECT** on `jellyfin_hdr10_60` (true 10-bit BT.2020/PQ animated kaleidoscope, CC-BY-SA — **not** natural footage). SDR VMAF is excluded from HDR perceptual claims; only code-value XPSNR, SSIM/PSNR, and FR CAMBI are reported.
  - **Continuous 10-minute trial (`tears_of_steel_1080p.webm`, 600s, 14,400 frames, `n_subsample=12` = 1,200 scored frames / 600 1s windows)**: **0 PASS / 2 REJECT**. Both `svt_p6_900p_q41_vb2_lp2` (`-12.37%` file / `-12.31%` pkt, `v0=+1.927`, `v1=+1.940`, `cambi_mean=-0.0166`, `0.95×` reference wall time) and `svt_p4_900p_q41_vb2_lp2` (`-10.55%` file / `-10.47%` pkt, `v0=+2.355`, `v1=+2.247`, `cambi_mean=-0.0173`, `2.01×` reference wall time) looked strong on averages yet failed tail gates decisively (`72/41` and `43/21` weak frames; `92` and `62` negative VMAF windows; `7` and `6` positive CAMBI windows) and reached **`1,012.0 MiB` (`P6`) / `922.7 MiB` (`P4`)** standalone RSS with `lp=2` (unsafe inside a 1 GB container).
- **Full-stack 1 GB / 2 vCPU cgroup v2 endurance (`1,000,000,000 B`, 0 swap, MongoDB 7 outside cgroup, aiohttp/SSE + prefetch I/O)**:
  - Zero OOM/OOM-kill events across all scenarios. Peak co-resident cgroup RAM was **`545.4 MB`** (`54.5%`) for SVT-AV1 P4 900p and **`543.4 MB`** (`54.3%`) for 120s `x265` 720p (observed cgroup-peak minus child-peak differences: 62.7 MB and 79.1 MB respectively; not simultaneous measurements or a fixed overhead).
  - Uncovered a real bug when `/sys/fs/cgroup/memory.pressure` is absent (`psi: null`): fixed in **PR #1237** (`fix/no-psi-cgroup-pressure-defer`) and verified inside the same 1 GB Docker cgroup v2 container.
- **P1 queue durability failure-injection (real MongoDB 7 + SQLite WAL + spawned crash/restart)**:
  - `360` mixed lifecycle cycles passed with `0` lost jobs, `0` duplicate deliveries, `0` lock-order violations, `0` orphaned chunks, and `unsettled_pending=False`.
  - Uncovered a quarantine vs failed-store split-brain bug on `FailedRecordPersistenceError`: fixed in **PR #1235** (`fix/quarantine-rollback-on-failed-persist`).


> **Review boundary:** The three passing tune evaluations represent only two source clips; the two equal-geometry successes are different CRFs on the *same* Sintel source (1024×436). The other pass, Tears of Steel, encodes 14.3% fewer pixels than its x265 reference. It is a useful sample-specific numeric result, not equal-resolution compression evidence, and cannot justify an automatic preset or wider retention eligibility. The per-trial JSON retains commands, byte counts, summarized gates, and selected weak-frame examples, not all per-frame score arrays. The 600s trial scores 1,200 of 14,400 frames; rejection is meaningful, but a numeric pass would not certify unscored frames. All displayed elapsed-time ratios are candidate wall time divided by reference wall time (lower is faster).

> **Reviewer production-reference cross-check (2027-01-01 17:26:47 UTC):** The active Railway encoder log was independently inspected for non-sensitive flags only. It confirms `libx265`, `fast`, CRF 26, pools=2, frame-threads=1, rc-lookahead=14, 720p height cap, `hqdn3d=1.2:1.2:4:4`, and `yuv420p10le`. That matches the short paired reference's relevant video settings; the continuous lab reference intentionally uses pools=4 as disclosed below. No owner source footage, names, links or credentials were collected; the original lab runs did not receive owner live logs. These are reference settings, not a live AV1 validation.

## Pinned Binaries & Environment

- **FFmpeg**: `n8.1.3-1018-g945159fc5b-20261130` (pinned tarball SHA-256 `3bd3f0fbc19de29dc1ab395ca8539cd4f202d6a95be6a7ff7a8e2ddb966f92da`, matching `Dockerfile:74-94`).
  - `ffmpeg` SHA-256: `080f4ec79a5f2a28e59cbacb4be1319dbefb7cf31fd5656418a9429c1b553e51`
  - `ffprobe` SHA-256: `06c42aceb3540ac7d536c1e8ce865259e3f39df211c6acb53c48606ef54fdea2`
- **Encoders**: `SVT-AV1 Encoder Lib v4.3.0-152-g5fdf6b2f3` (AVX-512), `x265 4.3+115-217c4f9b`, `libvmaf` (`vmaf_v0.6.1`, `vmaf_v1.0.16_3d0h`, `cambi:full_ref=true`, `xpsnr`).
- **Docker / cgroup**: Docker `29.10.0`, `CgroupDriver=systemd`, `CgroupVersion=2`, MongoDB `mongo@sha256:2e7d41a1f44c2298ee549ab9be485f1e09fc80864b39d55b2a738d7bd8651208`.
- **Reproducible scripts**: `docs/research/research_av1_real_footage_bench.py`, `docs/research/research_av1_real_footage_10m.py`, `docs/research/research_av1_real_footage_charts.py`, `docs/research/research_endurance_1gb_runner.py`, `docs/research/research_endurance_1gb_x265_long.py`, `docs/research/research_durability_fi.py`. Exact per-trial CLI `argv` arrays are recorded in `docs/research/av1-real-footage-and-1gb-endurance.json`.

## Lawful Open-Licensed Test Sources & True 10-Bit Proof

No restricted/NC-ND footage was used (Netflix ElFuente/Chimera skipped). Synthetic/animated clips are explicitly separated from live-action/natural camera sequences.

| Clip | Split | Geometry@FPS | Category | License / Provenance | SHA-256 (prefix) |
| --- | --- | --- | --- | --- | --- |
| `bbb_holdout_60` | `holdout` | `1920x1080@60` | sdr_60fps_cgi_nature | CC-BY 3.0 (Blender Foundation / Big Buck Bunny) | `6bfaf72d3613…` |
| `blue_sky_25` | `tune` | `1920x1080@25` | sdr_gradient_detail | No Copyright / No Restrictions (TU Munich / Xiph derf) | `1994ea37f6c3…` |
| `crowd_run_50` | `tune` | `1920x1080@50` | sdr_50fps_high_motion | Xiph derf research sequence (SVT) | `ecfc3ce5d779…` |
| `fourpeople_60` | `tune` | `1280x720@60` | sdr_720p60_native | Xiph derf research sequence | `94172020a1f5…` |
| `jellyfin_hdr10_60` | `hdr_separate` | `1920x1080@60` | hdr10_pq_bt2020_animated | CC-BY-SA (Jellyfin test files; animated kaleidoscope, NOT natural HDR) | `63aabfab83e5…` |
| `jellyfin_sdr10_60` | `tune` | `1920x1080@60` | sdr10_synthetic_kaleidoscope_60fps | CC-BY-SA (Jellyfin test media) | `90c739f2b241…` |
| `park_joy_holdout_50` | `holdout` | `1920x1080@50` | sdr_hfr_foliage_pan | No Copyright / No Restrictions (Xiph derf) | `b75920234464…` |
| `pedestrian_lowbitrate_25` | `holdout` | `1920x1080@25` | sdr_low_bitrate_derived | No Copyright / No Restrictions (derived ~600 kbps H.264 from pedestrian_area) | `4e20526a7153…` |
| `riverbed_25` | `tune` | `1920x1080@25` | sdr_water_high_complexity | No Copyright / No Restrictions (TU Munich / Xiph derf) | `b8ce95f97217…` |
| `sintel_true10_24` | `tune` | `1024x436@24` | sdr_native_10bit | CC-BY 3.0 (Blender Foundation / Sintel 16-bit PNG master) | `e0fd1efcf1da…` |
| `station2_25` | `tune` | `1920x1080@25` | sdr_dark_zoom_regular | No Copyright / No Restrictions (TU Munich / Xiph derf) | `40bb05cb5c58…` |
| `sunflower_holdout_25` | `holdout` | `1920x1080@25` | sdr_gradient_yellow_detail | No Copyright / No Restrictions (TU Munich / Xiph derf) | `195ae4a8364b…` |
| `tos_dark_24` | `tune` | `1920x800@24` | sdr_live_action_dark | CC-BY 3.0 (Blender Foundation / Tears of Steel) | `9d10129c2993…` |
| `tos_detail_24` | `tune` | `1920x800@24` | sdr_live_action_grain_detail | CC-BY 3.0 (Blender Foundation / Tears of Steel) | `c42d7c9bea73…` |
| `tos_lowbitrate_24` | `tune` | `1920x800@24` | sdr_low_bitrate_derived | CC-BY 3.0 (derived ~530 kbps H.264 from Tears of Steel) | `6546ed7ae057…` |
| `tos_vfx_holdout_24` | `holdout` | `1920x800@24` | sdr_live_action_vfx_motion | CC-BY 3.0 (Blender Foundation / Tears of Steel) | `19f9d93309bd…` |

> **Aspect-ratio note (`1920x800` ultrawide)**: On `1920x800` Tears of Steel clips, production `av1_shared_scout._FILTER` (`scale=-2:'trunc(min(720,ih)/2)*2'`) height-caps to **`1728x720`** (1,244,160 px), while `1600`-width-capped SVT-AV1 encodes at **`1600x666`** (1,065,600 px, `-14.3%` pixels). On 16:9 `1920x1080`, `x265` encodes at `1280x720` (921,600 px) and SVT-AV1 900p at `1600x900` (1,440,000 px, `+56.25%` pixels).

### Verified True 10-Bit Low-2-Bit Residue (Frame 0 Y Plane)
- `sintel_true10_24.mkv`: `{0: 111683, 1: 111394, 2: 111260, 3: 112127}`
- `jellyfin_hdr10_stage_60.mkv`: `{0: 713767, 1: 390348, 2: 487200, 3: 482285}`
- `jellyfin_sdr10_60.mkv`: `{0: 794885, 1: 347222, 2: 410195, 3: 521298}`

## P0 — AV1 Quality & Compression Findings

### Measured Charts

![SDR Tuning Matrix](av1-real-footage-tuning.svg)

![SDR Holdout Matrix](av1-real-footage-holdout.svg)

![HDR10 Separate Track](av1-real-footage-hdr10.svg)

### Parameter Ablation (`blue_sky_25`, 1080p25 Natural Gradient & Detail)

| Candidate | File Δ | Pkt Δ | VMAF Δ (V0 / V1) | Weak (V0/V1) | Worst CAMBI Δ | Time (vs x265) | Peak RSS | Verdict |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `p4_900_q40_base` | -32.23% | -31.98% | +1.139 / +0.025 | 10/9 | +0.0455 | 50.6s (4.13×) | 402.6 MiB | **REJECT** |
| `p4_900_q38.5_base` | -24.39% | -24.08% | +1.849 / +0.710 | 3/0 | +0.0450 | 46.2s (3.77×) | 402.8 MiB | **REJECT** |
| `p4_900_q38.5_tf0` | -21.54% | -21.22% | +1.796 / +0.687 | 3/2 | +0.0374 | 48.8s (3.99×) | 346.0 MiB | **REJECT** |
| `p4_900_q38.5_tune0` | -19.97% | -19.63% | +1.381 / +0.430 | 8/3 | +0.0190 | 45.9s (3.74×) | 400.0 MiB | **REJECT** |
| `p4_900_q38.5_tune2` | -37.88% | -37.67% | -1.888 / -2.478 | 38/64 | +0.0298 | 50.9s (4.15×) | 400.5 MiB | **REJECT** |
| `p4_900_q38.5_vb2` | +17.30% | +17.87% | +2.470 / +1.784 | 0/0 | +0.0016 | 52.8s (4.31×) | 400.2 MiB | **REJECT** |
| `p4_900_q38.5_la24_h5` | -24.39% | -24.08% | +1.849 / +0.710 | 3/0 | +0.0450 | 46.9s (3.72×) | 502.9 MiB | **REJECT** |
| `p4_900_q41_vb2` | -0.72% | -0.26% | +1.739 / +0.978 | 4/0 | +0.0053 | 53.1s (4.21×) | 392.7 MiB | **REJECT** |
| `p3_900_q39_vb2_h5` | +7.63% | +8.14% | +2.555 / +1.820 | 0/0 | +0.0027 | 91.5s (7.26×) | 502.6 MiB | **REJECT** |
| `p2_900_q40_vb2_h5` | +32.58% | +33.25% | +2.799 / +2.681 | 0/0 | +0.0098 | 187.3s (14.86×) | 511.7 MiB | **REJECT** |

Key engineering findings across all 70 evaluations:
1. **`enable-tf=0`** saves **`~55–59 MiB` peak RSS** on 1080p→900p (`402.8 → 346.0 MiB` SDR, `403.1 → 346.8 MiB` HDR10), but slightly hurts quality/size when combined with `vb2` on live-action detail (`tos_detail_24`: `+3.00%` file vs `-8.39%`, `weak_v0=3` vs `1`).
2. **`lookahead=24:hierarchical-levels=5`** at P4 produced **byte-identical** metrics to `la=8:h=4` on 4s clips while wasting **`+100.1 MiB` RSS** (`402.8 → 502.9 MiB`).
3. **`tune=2` (SSIM)** severely regressed VMAF (`-1.888 / -2.478`, `38/64` weak frames); **`tune=0` (VQ)** cut CAMBI by 58% (`+0.0450 → +0.0190`).
4. **`vb2`** (`tune=0:aq-mode=2:enable-variance-boost=1:variance-boost-strength=2:qp-scale-compress-strength=1:luminance-qp-bias=0`) dramatically improved dark gradients and eliminated weak frames on `tos_dark_24` (PASS at `CRF 41`) and `sintel_true10_24` (PASS at `CRF 48–49`), yet blew up size on `bbb_holdout_60` (`+107.04%`), `jellyfin_sdr10_60` (`+74.49%`), `jellyfin_hdr10_60` (`+72.52%`), `park_joy_holdout_50` (`+68.36%`), `crowd_run_50` (`+57.01%`), and `pedestrian_lowbitrate_25` (`+51.45%`).
5. **Production `hqdn3d=1.2:1.2:4:4` asymmetry**: High-frequency water/foliage clips (`riverbed_25`, `crowd_run_50`, `park_joy_holdout_50`) showed `+57%` to `+75%` larger raw SVT-AV1 outputs with `+10` to `+17` higher VMAF than denoised `x265`, plus tiny positive FR CAMBI deltas (`3e-6` to `1.8e-5` on `riverbed_25`).
6. **Presets slower than P4** (`P3` at `7.26×`, `P2` at `14.86×` with `h=5`) bloated file size (`+7.63%`, `+32.58%`), cost `>500 MiB` encoder RSS, and still failed CAMBI on `blue_sky_25`.

### HDR10 Separate Track (`jellyfin_hdr10_60`, True 10-Bit BT.2020/PQ)

> **Warning:** SDR VMAF is **not** used as proof of HDR perceptual quality. This clip is a synthetic CC-BY-SA kaleidoscope lacking mastering-display/CLL SEI (`User Data Unregistered SEI` only).

| Clip | Candidate | File Δ | Pkt Δ | XPSNR Y Δ | Worst CAMBI Δ | Time (vs x265) | Peak RSS | Verdict |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `jellyfin_hdr10_60` | `p4_900_q38.5_base` | -5.52% | -4.89% | +3.88 dB | +0.5075 | 80.8s (2.72×) | 403.1 MiB | **REJECT** (`cambi(4)`) |
| `jellyfin_hdr10_60` | `p4_900_q34_h4` | +14.23% | +15.10% | +5.00 dB | +0.3535 | 84.3s (2.83×) | 401.5 MiB | **REJECT** (`file_bytes, packet_bytes, cambi(4)`) |
| `jellyfin_hdr10_60` | `p4_900_q38.5_tf0` | -8.26% | -7.66% | +3.97 dB | +0.5891 | 70.3s (2.32×) | 346.8 MiB | **REJECT** (`cambi(4)`) |
| `jellyfin_hdr10_60` | `p4_900_q38.5_vb2` | +72.52% | +74.09% | +6.09 dB | +0.1427 | 93.3s (3.08×) | 405.8 MiB | **REJECT** (`file_bytes, packet_bytes, cambi(4)`) |

### Continuous 10-Minute Trial (`tears_of_steel_1080p.webm`, 600s / 14,400 Frames)

Source: `tears_of_steel_1080p.webm` (CC-BY 3.0, live-action `1920x800@24`, explicit `tv/bt709` on ref & cand). Scored continuously across all `600s` at `n_subsample=12` (`1,200` scored frames across `600` 1s windows). Reference uses `pools=4` (byte-identical to `pools=2` on the 10s probe: `401,638 B`) and SVT-AV1 uses `lp=2` on a 4-vCPU AVX-512 host.

| Encode | File Bytes (Δ) | Pkt Bytes (Δ) | Sorted PTS | VMAF Δ (V0 / V1) | Weak (V0/V1) | Neg 1s Windows (V0/V1/SSIM/Y/Cb/Cr) | CAMBI mean / worst (pos wins) | Wall (vs x265) | Peak RSS | Verdict |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `x265_720p_q26_la14_pools4` (ref) | `104,656,539` | `104,409,004` | `14,400` | baseline | — | — | baseline | `1099.5s` (`1.00×`) | `492.5 MiB` | ref |
| `svt_p6_900p_q41_vb2_lp2` | `91,709,704` (**-12.37%**) | `91,558,057` (**-12.31%**) | exact | `+1.927 / +1.940` | `72 / 41` | `92 / 97 / 101 / 214 / 99 / 105` | `-0.0166 / +0.0675` (`7/600`) | `1042.8s` (`0.95×`) | **`1,012.0 MiB`** | **REJECT** |
| `svt_p4_900p_q41_vb2_lp2` | `93,616,552` (**-10.55%**) | `93,479,245` (**-10.47%**) | exact | `+2.355 / +2.247` | `43 / 21` | `62 / 57 / 51 / 147 / 52 / 51` | `-0.0173 / +0.0389` (`6/600`) | `2213.4s` (`2.01×`) | **`922.7 MiB`** | **REJECT** |

Key takeaways from the continuous 600s trial:
1. **Averages hide catastrophic tails**: Both candidates achieved `-10.5%` to `-12.4%` smaller files and packet bytes, exact sorted PTS cadence, positive mean VMAF (`+1.93` to `+2.36`), positive mean VMAF-v1 (`+1.94` to `+2.25`), and negative mean CAMBI (`-0.0166` to `-0.0173`), yet continuous 1s-window checks caught worst frames down to `-6.79` (`P6`, frame `12240`) and `-5.79` (`P4`, frame `9960`), worst 1s VMAF windows of `-4.25` (`P6`) and `-2.63` (`P4`), and `147–214` negative PSNR-Y windows.
2. **Selected clips do not predict full-movie stability**: `p4_900_q41_vb2` passed on the 4s `tos_dark_24` clip (`-3.80%`, `0/0` weak), yet failed over 10 continuous minutes of the same film.
3. **`P4` materially improves tails over `P6`** (`weak_v0 72→43`, `weak_v1 41→21`, `neg_v0 92→62`, `cambi_worst +0.0675→+0.0389`) at `+1.8%` size and `2.12×` runtime, yet still fails strict gating.
4. **These continuous `lp=2` trials are unsafe for the Railway 1 GB budget**: Even standalone FFmpeg/SVT-AV1 peaked at `1,012.0 MiB` (`P6`) and `922.7 MiB` (`P4`) before adding any bot work; the P4 peak alone leaves only about 32.5 MB under a decimal 1 GB limit. This is unsafe to promote on this workload, not a universal LP2 limit.

> **Probe-order disclosure**: The running `run_10min_tos.py` used `ffprobe -show_entries packet=size,pts -of csv=p=0`, which emits fields in `pts,size` declaration order. All three completed MP4s were preserved via hardlinks and re-probed with `-of json` and sorted presentation PTS (`research_av1_real_footage_10m.py` is fixed).

## P0 — Full-Stack 1 GB / 2 vCPU Cgroup v2 Endurance

Container limits: `--memory=1000000000 --memory-swap=1000000000 --cpus=2` (effective kernel `memory.max = 999,997,440 B`, zero swap, no `/sys/fs/cgroup/memory.pressure`). Real MongoDB 7 ran outside the bot cgroup. Concurrent load: 1,000-job queue, real `aiohttp` `/healthz`, `/readyz`, `/api/overview`, `/api/queue`, 2× `/api/stream` SSE clients, and 8 MiB/2s prefetch disk I/O (`1,864` HTTP OK, `0` HTTP errors, `1,544` SSE events, `~2,888 MiB` prefetch written across full run + 120s x265 run).

![Full-Stack 1 GB Endurance](full-stack-1gb-endurance.svg)

| Scenario | Wall | Peak Cgroup | Peak Anon | FFmpeg RSS | Avg CPU / Throttled | Loop p95 / max | OOM / Kill | Notes |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `idle_dashboard_sse` | 11.85s | 92.4 MB | 77.6 MB | — | 0.06 / 0.0s | 1.47 / 48.65 ms | 0 / 0 | 24 FDs |
| `x265_720p_120s_tos` | 383.02s | 543.4 MB | 509.1 MB | 464.3 MB | 1.99 / 58.6s | 7.86 / 69.97 ms | 0 / 0 | 2,880 frames (7.51 fps), 19.0 MB out, 22 end FDs |
| `svtav1_p4_900p_20s_bbb` | 314.48s | 545.4 MB | 527.4 MB | 482.7 MB | 1.11 / 3.6s | 7.16 / 51.97 ms | 0 / 0 | Serial semaphore blocked waiter; probe deferred (`593 < 768 MiB`); 24 end FDs |
| `cancel_and_cleanup` | 11.87s | 387.8 MB | 371.5 MB | 316.6 MB | 0.99 / 0.3s | 2.07 / 60.47 ms | 0 / 0 | Cancelled (`rc=-9`), 0 `/dev/shm` leaks, RAM returned to 94.1 MB |
| `pressure_defer_before_1237` | 1.03s | 900.7 MB | 884.6 MB | — | 0.31 / 0.0s | 1.00 / 218.55 ms | 0 / 0 | **Bug reproduced**: `gov_state=MODERATE`, `x265_deferred=false` (`psi: null`) |
| `pressure_defer_after_1237` | targeted | 903.2 MB | 897.0 MB | — | — | — | 0 / 0 | **Fixed (PR #1237)**: `gov_state=PRESSURE`, pause hook engaged, `x265` deferred |

> **Harness history**: An initial `endurance_runner.py` step tried stream-copying VP8 Tears of Steel into `.mp4` (`moov atom not found`, `rc=183`, `0.2s`). That was rerun cleanly in `research_endurance_1gb_x265_long.py` using `tos_120s.webm` (`rc=0`, 2,880 frames).
> **Key headroom insight**: The difference between the observed cgroup and FFmpeg RSS peaks is 79.110 MB for x265 and 62.743 MB for AV1 in these scenarios (decimal MB). They are separately sampled peaks, not an additive overhead estimate. Do not use either gap as a universal bot memory allowance.

## P1 — Queue Durability Failure Injection (Real MongoDB 7 + SQLite WAL)

| Test | Status | Key Measured Evidence |
| --- | --- | --- |
| `sqlite_sigkill_recovery` | PASS | Child killed with `SIGKILL` (`-9`), `last_acked=30`, `recovered_rows=30`, `PRAGMA quick_check=ok`, `atomic_match=true` |
| `mongo_writeconcern_ambiguous_ack` | PASS | Real MongoDB 7 `writeConcernError` (code 64) committed before error; reconcile finalized exactly once (`remaining_jobs=1`) |
| `mongo_precommit_drop_and_retry` | PASS | Real MongoDB 7 `closeConnection: true` pre-commit; revision-guarded retry succeeded (`1 -> 2`) |
| `mongo_chunked_blob_and_conflict` | PASS | `chunks_gen1=4`, `live_gens=1`, `stored_gens_after=1`, `chunks_leaked=0`, external rev conflict marked `["batches", "queue", "queue_meta"]` unhydrated and refused writes (`save_refused_after_conflict=true`). *(Initial harness armed `failCommand` before `_stage_chunks`, fixed to arm after staging.)* |
| `mongo_delivery_receipt_crash_restart` | PASS | Spawned child exited abruptly after `begin` + `record_split`; restarted process blocked duplicate `begin()`, rejected stale revision, preserved split parts `{0: 1001, 1: 1002}` |
| `failed_store_capacity_and_unwritable` | PASS | Unwritable dir and cap=200 both raised `FailedRecordPersistenceError` without silently truncating queue job or 200 stored records |
| `mongo_360_mixed_lifecycle_soak` | PASS | **360 cycles** in `31.10s`: `lost_jobs=0`, `duplicate_deliveries=0`, `lock_violations=0`, `mongo_jobs_remaining=200`, `retired_jobs=180`, `retained_heap_bytes=583,894`, FDs `17 -> 15`, lag `p95=7.75 ms` / `max=23.68 ms`, `orphaned_chunks=0`, `unsettled_pending=false` |
| `quarantine_vs_failed_persist_split_brain` | **FIXED** | Reproduced before PR #1235 (`mem count 2->3`, `held False->True` while `persist_failed_jobs()` raised); fixed with rollback + disk restore + conditional mirror drop in **PR #1235** |

## Related PRs

- **PR #1235** — `fix/quarantine-rollback-on-failed-persist` (rebased SHA `df697509cf444acca7f1d6acaa4458dc55568b67`, CI run `53186932649`, **9/9 PASS**)
- **PR #1237** — `fix/no-psi-cgroup-pressure-defer` (rebased SHA `ef0e8af827ae83c30f53121202abb221f5ce71b7`, CI run `53187151246`, **9/9 PASS**)

## Proven vs Untested

- **Proven**: Strict real-footage AV1 gates on 16 open-licensed SDR/HDR10 clips (70 short-clip evaluations including 5 independent holdouts and native 10-bit proof), continuous 10-minute (600s, 14,400 frames) Tears of Steel `x265` vs `SVT-AV1 P6` / `P4` trial (`n_subsample=12` = 1,200 scored frames / 600 1s windows), real `1,000,000,000 B` / 2 vCPU cgroup v2 full-stack endurance with MongoDB 7 outside cgroup (zero OOM), PR #1237 pressure-defer fix inside real `psi: null` cgroup v2, real MongoDB 7 + SQLite WAL crash/failpoint injection and 360-cycle soak, and PR #1235 quarantine rollback fix.
- **Untested / Out of scope**: Actual owner production Railway logs/settings (none provided), natural camera-captured HDR10 with mastering-display/CLL SEI (only CC-BY-SA animated Jellyfin kaleidoscope was available under open license), live Telegram upload/download RPC behavior, multi-hour continuous SVT-AV1 production queues under Railway noisy-neighbor throttling, full `n_subsample=1` scoring across all 14,400 frames of Tears of Steel (10m trial used `n_subsample=12`), and human subjective blind viewing tests.
