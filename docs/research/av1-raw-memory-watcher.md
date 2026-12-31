# Strict raw memory polling for explicitly bounded AV1 probes

![Controlled raw-poll proof](av1-raw-memory-watcher.svg)

Explicit AV1 admission uses raw cgroup usage without reclaimable cache credit. The shared in-flight watcher previously polled general memory telemetry, which subtracts inactive file cache and may fall back to host memory. That can report 284 MiB available when raw cgroup headroom is only 84 MiB.

In explicitly admitted small v2 AV1 paths, use fresh explicit raw telemetry on every poll. If the checked cgroup/required stat becomes unavailable or its read errors, stop the disposable operation and await its cleanup rather than treating host availability as safe. The stop threshold remains 128 MiB. Non-AV1/general watcher behavior and larger/unbounded encode behavior remain unchanged.

Controlled before/after with exact watcher functions and injected telemetry: raw pressure, unknown limit, incomplete stat, read error. Old: 4/4 operations completed. New: 4/4 cancelled and reaped. New tests also cover initial unknown admission (no launch) and the unchanged general watcher. This is not a live Railway OOM observation.
