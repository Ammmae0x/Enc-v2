# Natural-footage holdout: Q40.5 QM/TF does not generalize yet

**Report only; no production preset or admission change.** Follow-up to [authored synthetic retention experiments](av1-pinned-relative-cambi.md) (#1278). Those two sample successes did not guarantee natural-content quality. We tested the fixed candidate without tuning on two actual camera-recorded 1080p sequences; both failed strict gates despite improving average VMAF and reducing size.

![Measured VMAF per-frame deltas on real footage](av1-natural-relative-cambi.svg)

## Source and provenance

Taurus Media Technik (2001), via the public [Xiph test-media collection](https://media.xiph.org/video/derf/) and its [1080p source readme](https://media.xiph.org/video/derf/ftp.ldv.e-technik.tu-muenchen.de/pub/test_sequences/1080p/ReadMe_1080p.txt), which declares no copyright/use restrictions and BT.709, 1080p25, 4:2:0. Neither source was tuned on in #1278. The video-only raw data was obtained with HTTP Range 0–311040635 (311,040,636 bytes; 36-byte Y4M header, then exactly 100 frame records). Verified native 1920×1080, yuv420p, 25/1, duration 4.000000 s. Source clips not bundled in this repository.

| Clip | Original raw Y4M | SHA-256 of first 100 frames |
|---|---|---|
| station2 | [Xiph Y4M](https://media.xiph.org/video/derf/y4m/station2_1080p25.y4m) | `05d8d2c45d5ada2a181ec9e5cd2cef75acd2b70d2a3fd6413b71aa79ddbeb127` |
| tractor | [Xiph Y4M](https://media.xiph.org/video/derf/y4m/tractor_1080p25.y4m) | `2806d862f4dd48fc2f5c74848ff077ebe0489f19bcea738981cb2f6f018a6ece` |

Raw source was wrapped into **lossless** H.264 MP4 (x264 QP0, BT.709 declared from the source documentation, no resize/retime/denoise). Independent SHA-256 per-frame witnesses verified original raw → wrapped H.264 → bounded FFV1 stage, all 100 pixels/timestamps equal per clip; profile, native rational PTS and output geometry matched. The wrapper is a test fixture, not a claim about a compressed camera source's native H.264 coding.

## Method

- Exact Dockerfile FFmpeg archive (SHA-256 verified; same pin as #1278) and SVT-AV1 4.3.0-152. Two logical CPU affinity, local Linux child RSS via wait4. No cgroup memory limit or co-resident Railway-bot validation.
- x265 fast Q26/LA14 720p with hqdn3d vs report-only AV1 P4 900p LP1. All frames scored at 1080p display using both pinned VMAF models, SSIM, Y/Cb/Cr PSNR, weak-frame and one-second windows, FR and raw CAMBI, and exact file/packet sizes.
- Fixed Q40 stock and Q40.5 QM/TF (same offline candidate as the prior study, no per-source retuning) on both. QM/TF adds `enable-qm=1:qm-min=2:qm-max=15:chroma-qm-min=8:enable-tf=2`. After reviewing both failed holdouts, two exploratory trials (tractor Q39.75 and station2 Q35); those are **post-holdout tuning**, not new independent evidence. None of these experiments expands the runtime allowlist.

## Full results

| Source / candidate | Phase | File Δ | Packet Δ | VMAF v0/v1 Δ | Weak v0/v1 | FR CAMBI | Relative CAMBI peak Δ / positive seconds | RSS MiB | Wall s | Result |
|---|---|---:|---:|---:|---:|---|---:|---:|---:|---|
| station2 / q40 | fixed | -41.04% | -40.73% | +3.707/+1.546 | 1/1 | rejected | -0.000675 / 4 | 395.9 | 35.71 | REJECT |
| station2 / q40.5-qmtf | fixed | -41.47% | -41.16% | +3.799/+1.335 | 1/3 | rejected | -0.000481 / 3 | 394.7 | 30.02 | REJECT |
| station2 / q35-qmtf | tune | -21.14% | -20.61% | +6.596/+3.974 | 0/0 | rejected | +0.000171 / 3 | 395.5 | 33.53 | REJECT |
| tractor / q40 | fixed | -8.28% | -8.08% | +3.108/+2.220 | 6/1 | passed | +0.035274 / 4 | 397.9 | 39.44 | REJECT |
| tractor / q40.5-qmtf | fixed | -9.51% | -9.30% | +3.066/+2.162 | 10/1 | passed | +0.004861 / 4 | 399.9 | 35.69 | REJECT |
| tractor / q39.75-qmtf | tune | -3.90% | -3.67% | +3.693/+2.624 | 6/0 | passed | +0.004118 / 4 | 400.4 | 35.11 | REJECT |

All six candidates passed file and packet size gates. All six failed strict quality. Every candidate had nonnegative one-second fidelity averages, but five had weak VMAF frames. Averages alone cannot establish retention.

## Findings

- **Tractor:** fixed Q40.5 QM/TF saves 9.51% file bytes against x265, VMAF +3.066/+2.162; still 10/1 weak frames. FR CAMBI clamped to zero, while raw CAMBI worsened in all four seconds and peak by +0.004861. QM/TF reduced the stock Q40 raw peak increase (+0.035274), but did not eliminate it. Q39.75 improved mean VMAF and recovered secondary weak frames, but six primary weak frames and four worsening raw CAMBI windows remain; −3.90% size is not enough to justify accepting it.
- **Station2:** fixed Q40.5 QM/TF saves 41.47%, VMAF +3.799/+1.335, but weak frames 1/3 and three positive FR/raw CAMBI seconds. Q35 QM/TF clears all VMAF weak frames and saves 21.14%, yet banding still fails (FR mean +0.00013428, worst second +0.00028444, raw peak +0.000171). The changes are small estimator deltas; the strict rule rejects them, not proof of visible banding. Do not weaken gates just to obtain a PASS.
- Real camera footage confirms why the new gate is useful: #1277 correctly exposes a regression not reflected in FR CAMBI or headline VMAF. These results support retaining the known x265 reference until better source-scoped settings are verified. Experiment with equal-geometry AV1 and carefully measured source-aware settings next; no generalization or new default.
- Tractor x265 reference encode 17.775 s / 384,688 KiB; station2 x265 13.562 s / 387,116 KiB. Local AV1 peaks roughly 395–400 MiB, slower than x265. No inference about full Railway 1 GB survival.

## Reproduce

Use the exact pinned binary archive from Dockerfile with SHA-256 validation. Download only the verified 100-frame ranges from the URLs above, saving as `tractor.y4m` and `station2.y4m`. A standard HTTP range request (`curl --range 0-311040635 --max-filesize 311040636 ...`) should return 206 and a matching Content-Range. Verify the SHA-256 before use.

`python3 docs/research/research_av1_natural_holdout.py --ffmpeg-dir /path/to/pinned/bin --source-dir /path/to/raw --output /tmp/enc-natural-study`

[JSON evidence](av1-natural-relative-cambi.json) contains actual metric arrays, raw and derivative SHA-256s, exact file/packet counts and gate decisions. `python3 -m pytest -q tests/test_av1_natural_relative_cambi_report.py` replays all six measured metric rows through the current scout without fetching media or launching FFmpeg.
