# AV1 optional probe — verified input geometry for memory floor

![Controlled memory-floor scope evidence](av1-probe-source-memory-floor.svg)

The small-cgroup optional SVT probe estimates decoder/encoder allocation headroom from the flattened MediaProfile. A mismatched raw selected stream could supply a 512 MiB floor even when its explicit geometry and precision identified a UHD 10-bit input (the matching actual UHD10 profile uses a 768 MiB floor). That is not valid evidence for launching a disposable probe.

The existing selected-source contradiction check used by optional full-length retry is now shared with the probe floor. Explicit known geometry, codec, pixel format, bit-depth or attached-picture inconsistencies fail closed before sample encoder allocation. Valid and metadata-only callers retain previous floors. The shared check deliberately does **not** apply full-length retry's cadence range to probes: a recognized 60fps profile retains the existing 512 MiB floor.

## Evidence

Actual extracted floor and scale recognizer, controlled profile fixtures: six contradictory cases previously returned 512 MiB; now all six reject. Matching 1080p8 512 MiB, unknown metadata 512 MiB, 60fps 512 MiB, actual matching UHD10 downscale 768 MiB remain unchanged. The regression tests cover all six cases and all four controls. This is controlled memory-admission evidence, not measured total process RSS or a production OOM reproduction. Foreground encoder and quality/default settings are untouched.
