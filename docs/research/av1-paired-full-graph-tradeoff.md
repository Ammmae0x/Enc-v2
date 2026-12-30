# Paired full fidelity graph: speed versus peak process memory

![Measured full VMAF shared graph trade-off](../images/av1-paired-full-graph-tradeoff.svg)

A paired graph can share the filtered source between the two libvmaf
instances, as already done for the inexpensive paired PSNR scout.
However, VMAF state is larger, so two simultaneous full graphs can
raise peak RSS even if they save source decoding and filtering.

Pinned FFmpeg 8.1 / SVT 4.3, two CPU affinity, the same two neutral
HEVC10 native 720p24 sources and direct four-second seek as
[direct full fidelity validation](av1-direct-full-fidelity.md).
Same encoded x265 and AV1 sample files, no subsampling, all five
metrics, same 96 aligned decoded frames.

| Source / approach | Wall seconds | Peak process RSS KiB | CPU seconds | Per-frame metrics |
|---|---:|---:|---:|---|
| A / sequential | 10.315 | 247588 | 19.805 | reference |
| A / paired, one thread per instance | 9.673 | 292324 | 16.962 | exact |
| A / paired, two threads per instance | 9.654 | 402792 | 18.659 | exact |
| B / sequential | 10.136 | 247956 | 19.676 | reference |
| B / paired, one thread per instance | 9.756 | 289176 | 17.262 | exact |
| B / paired, two threads per instance | 9.549 | 409756 | 18.604 | exact |

Canonical per-frame metric JSON hashes match the prior direct
full-fidelity measurements in all cases:
A reference `f891817a72c17afaa864bc429b27adbd3b36ecd1d1b60c5cab9fd4f86e9592ef`,
candidate `0bf032e20a1bb3fe5d8235886d30f0f8c97aeb8f2b7fced2a1c0e60a504103e9`;
B reference `d815ace72bfa9f8c10bc76053f9f281f91d7001af01af243786639c83fedb76f`,
candidate `171da774acdbc9a97b7e48d96487d9fc56f408b853d331744d6a0f4c50218001`.

One thread per VMAF instance saves only 3.7–6.2% elapsed time with
16.6–18.1% higher peak RSS. Two threads per instance offers little
additional time saving but increases peak RSS by 62.7–65.3%. In a
1 GiB Railway container the small speed gain does not justify raising
the memory exposure; retain sequential full fidelity metrics and the
existing headroom and deadline checks. This is a local measurement
of processes, not a Railway cgroup or whole-service peak claim.
No encoder admission, preset, production deployment or behavior changes.
