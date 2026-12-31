# Native720 quality-first: actual deadline witness

![Actual preview execution timelines and completed quality gates](av1-native720-quality-first-deadline.svg)

The guarded P5/Q35/Tune1/QPC3 native720 proposal in [the original-detail study](av1-native720-quality-first-original-detail.md) retains strong filtered and original fidelity, but four metric subprocesses plus staging, encode, timestamp witness and paired-PSNR can exceed the ordinary 120s full preview. Here the exact 48s controlled source B packet signature is repeated; the actual preview computes offsets 7, 24, 40 and selects 7, 40, 24 by the packet proxy. FFmpeg 8.1.3, two lab cores, SVT LP1/LA8/H4 with the existing bounded command rewrites. The application preview and both scout modules' actual control flow and tools run; the local lab adapts only admission telemetry/watcher, semaphore, profile and subprocess invocation. Local child RSS from wait4 is not Railway cgroup memory. Source generation is excluded from preview time; live source profiling, semaphore wait and all subsequent windows count toward the deadline.

| Deadline | Actual wall | Completed full-quality windows | Child peak | Result |
|---:|---:|---:|---:|---|
| 120s | 120.009s | 2/3 | 349.0 MiB | Inconclusive; cancellation interrupted the third sample |
| 210s | 156.919s | 3/3 | 348.5 MiB | Sample quality-size evidence only, never production admission |

The longer run reproduces the first two windows' exact reference/candidate byte counts, paired-PSNR decisions and full quality dictionaries. It completes the third window and all checks. No simultaneous media tools; timeout cancellation kills the lab tool's process group and the temporary work directory is verified empty after both runs.

| Offset | x265 Q26 bytes | AV1 bytes | Size Δ | Filtered VMAF Δ | Original VMAF Δ | Weak / negative 1s | FR CAMBI mean/worst Δ |
|---|---:|---:|---:|---:|---:|---|---|
| 7s | 955,495 | 903,853 | -5.405% | +1.60345 | +1.57888 | 0 / 0 (both domains) | +0.000000/+0.000000 |
| 40s | 1,049,552 | 1,000,626 | -4.662% | +1.79045 | +1.77033 | 0 / 0 (both domains) | +0.000000/+0.000000 |
| 24s | 1,025,245 | 1,008,936 | -1.591% | +1.68675 | +1.66841 | 0 / 0 (both domains) | +0.000000/+0.000000 |

Aggregate sample size 3,030,292 → 2,913,415 bytes (-3.857%). This is the actual V0 runtime metric path on one controlled source, not an independent V1 test or full-video guarantee. Only the exact qualified native720 quality-first recipe gets a bounded 210s preview; default quick 90s, ordinary full 120s, other quality-first families 120s, per-tool deadlines and headroom guards are unchanged. A busy semaphore or already-expired source/profile time still fails safely. The report displays actual budget and wall time. [Raw per-subprocess evidence](av1-native720-quality-first-deadline.json).
