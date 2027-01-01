# Bounded one-worker AV1 retention metric budget

The optional one-worker VMAF mode trades throughput for lower child memory. Its original per-metric timeout was identical to the two-worker mode (35 s), even though actual high-contrast motion measurements exceeded that limit. The [strict MKV motion holdout](av1-retention-mkv-motion-color-proof.md) shows the result must be rejected for quality despite a much smaller AV1 file; a timeout could previously leave this useful rejection unknown.

![Actual end-to-end local replay timeline](av1-retention-one-worker-deadline.svg)

## Reproduction on the same qualified source

The actual report-only window orchestration, exact lossless stage, ffprobe witnesses and measured FFmpeg commands were executed locally against the same controlled silent H.264 BT.709 1080p30 120-frame source as the holdout, using Q43.75/one worker and x265 Q26/LA14 reference. The instrumented local process runner enforced the actual subprocess timeouts and checked cleanup; it did not exercise the Railway cgroup watcher or small-container AV1 command rewrite. Two pinned local cores, FFmpeg 8.1.3/SVT4.3. The overall stage context's 210 s deadline was unchanged in both executions.

| Measurement | Original one-worker limit | Proposed one-worker limit |
| --- | ---: | ---: |
| Individual VMAF timeout | 35 s | 55 s |
| Full stage context deadline | 210 s | 210 s |
| Total elapsed | 98.370 s, incomplete | 188.736 s, complete |
| Metric calls successfully completed | 0/4 | 4/4 |
| Slowest completed metric | — | 46.935 s |
| Largest measured media-tool child peak RSS | 388,444 KiB | 388,952 KiB |
| Result | First metric timeout at 35.072 s | Explicit strict quality rejection |
| Temporary workspace and semaphore | Cleaned/released | Cleaned/released |

The longer completed run was not a speed improvement: it obtained the complete evidence without extending the existing total deadline. Compared with the independent completed holdout, the report reproduced exactly the file sizes, all six mean and worst-window deltas, negative-window counts, weak-frame evidence and full-reference CAMBI; 11 selected decision fields matched. It still rejects Q43.75 (756,890 → 401,288 bytes, 4 SSIM-negative windows, one weak VMAF v1 frame and 2 positive CAMBI windows). No quality margin, recipe, admission floor, model, production encoder or preset is changed.

The adjustment applies only to an explicit one-worker retention trial. Default two-worker VMAF remains 35 s per call. The 60 s verified-source stage limit, 40/80 s encode caps, 768 MiB metric memory floor, existing watched subprocess termination and 210 s overall cap remain intact. A failed/expired metric still fails closed, releases the media semaphore and removes the workspace; no partial pass is fabricated.

[Exact local event and report JSON](av1-retention-one-worker-deadline.json).
