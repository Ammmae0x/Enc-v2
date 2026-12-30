# 1080p30 H.264 8-bit → 720p AV1 full quality frontier

![Measured candidate frontier](./av1-native1080p30-quality-frontier.svg)

**Research only.** Local FFmpeg 8.1 and SVT-AV1 4.3, taskset two CPUs, actual low-memory governor. No production codec, preset or deployment changes.

Generated a neutral 24-second 1920×1080 H.264 8-bit 30fps input from testsrc2, mixed contrast and deterministic temporal/uniform noise (source filter: eq=contrast=0.62:brightness=-0.06:enable=between(t,8,16),noise=alls=4:allf=t+u:all_seed=19697), libx264 veryfast CRF18, 2 threads and GOP120. Same fixed existing scale/denoise filter, yuv420p10le, x265 CRF26 fast LA14 and measured actual AV1 memory governor, each full 720-frame source/reference/candidate PTS sequence matched. Three separately generated fixture containers have differing hashes but identical x265 packet signatures, bytes and full pooled quality, so speed deltas use each own sequential reference.

| Reference run | Time (s) | Bytes | Peak KiB | VMAF | SSIM | PSNR Y/Cb/Cr |
|---|---:|---:|---:|---:|---:|---|
| 1 | 38.935 | 3,423,669 | 389,792 | 94.445578 | 0.998623 | 43.951111/42.912286/41.210975 |
| 2 | 39.842 | 3,423,669 | 389,512 | 94.445578 | 0.998623 | 43.951111/42.912286/41.210975 |
| 3 | 40.301 | 3,423,669 | 389,524 | 94.445578 | 0.998623 | 43.951111/42.912286/41.210975 |

Worst candidate-minus-reference 1-second window across each full metric, and count of individual paired VMAF losses greater than 2. All five worst deltas must be nonnegative, weak count zero, candidate bytes <= reference and encode faster.

| SVT candidate | Time (s) | Peak KiB | Size Δ | Speed gain | VMAF | SSIM | Y | Cb | Cr | Weak | Decision |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|
| P7-Q34-T1-QPC2-bounded | 25.348 | 338,272 | +0.46% | +34.90% | -0.15953 | -0.0005608 | +0.13824 | -0.22648 | +0.24402 | 6 | Reject |
| P8-Q34-T1-QPC2-bounded | 19.760 | 295,228 | +16.34% | +49.25% | -0.50947 | -0.0006815 | +0.08635 | -1.05091 | +0.04501 | 20 | Reject |
| P8-Q33-T1-QPC2-bounded | 20.069 | 294,512 | +27.39% | +48.46% | -0.25153 | -0.0005923 | +0.32198 | -0.74433 | +0.50998 | 9 | Reject |
| P7-Q34-T4-QPC2-bounded | 29.340 | 340,772 | -4.42% | +26.36% | +0.49042 | +0.0001947 | +0.56689 | +0.92004 | -0.56108 | 16 | Reject |
| P7-Q35-T4-QPC2-bounded | 29.255 | 340,336 | -15.48% | +26.57% | +0.23620 | +0.0001326 | +0.28674 | +0.70781 | -0.82060 | 17 | Reject |
| P7-Q34-T4-QPC3-bounded | 29.452 | 340,220 | -15.77% | +26.08% | +0.20181 | +0.0001204 | +0.23327 | +0.66113 | -0.86036 | 22 | Reject |
| P7-Q33-T4-QPC3-bounded | 33.674 | 339,976 | -6.27% | +16.44% | +0.43765 | +0.0001808 | +0.49863 | +0.83343 | -0.60474 | 12 | Reject |
| P6-Q34-T4-QPC3-bounded | 42.297 | 340,952 | -20.51% | -4.95% | +0.35350 | +0.0001900 | +0.42073 | +0.94849 | -0.60893 | 14 | Reject |
| P6-Q33-T4-QPC3-bounded | 42.905 | 340,108 | -10.49% | -6.46% | +0.50544 | +0.0002416 | +0.67911 | +1.13489 | -0.38461 | 12 | Reject |

The measured results distinguish faster comparison/encoding from production quality qualification. No candidate is enabled based on one source. A positive full test still needs an independent holdout, cgroup validation, and a source-qualified decision.
