# AV1 optional probes: preserve the admitted cgroup observation

![Controlled before/after result](av1-admission-snapshot-watcher.svg)

Three optional AV1 paths used an explicit cgroup headroom check, but handed the in-flight watcher a separate, general telemetry observation. A less-specific or stale larger limit can make the watcher take its unmonitored fast path even when explicit admission confirmed a 1 GiB cgroup.

The fresh explicit admission helper now returns the exact snapshot it validated. The media sampler and CRF test supply that snapshot to the watcher. Target-size slicing also refreshes explicit admission immediately before a guarded AV1 launch and supplies its result to the watcher. Non-AV1 and unbounded probe behavior remain unchanged. No RAM threshold, codec quality, or production preset changed.

## Controlled evidence

Injected admission: 1 GiB explicit limit and 800 MiB free; general read reports 2 GiB, then pressure falls to 127 MiB. The real watcher runs with a 1 ms test polling interval and an independently cancellable mock operation. This is a controlled lifecycle experiment, not a recorded live Railway OOM.

| Route | Old operation | Corrected operation | Cleanup |
|---|---|---|---|
| Media sampling | Completed (watcher bypassed) | Pressure stop | Reaped |
| CRF test | Completed (watcher bypassed) | Pressure stop | Reaped |
| Target-size slice | Completed (watcher bypassed) | Pressure stop | Reaped; scratch removed |

All three before/after cases run with identical injected observations; the corrected path uses the explicit admission snapshot and cancels before the mock finishes. The tests also verify that the helper returns the very snapshot that passed admission. Existing production watcher threshold remains 128 MiB; no live runtime tuning or preset activation.
