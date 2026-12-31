# AV1 optional UHD probe — verified decoder precision

![Actual parser/floor fixture](av1-uhd-probe-precision-floor.svg)

The optional AV1 probe used the lower UHD-to-720p 640 MiB floor for any input whose flattened precision did not look high-bit-depth. Actual MediaProfile fixtures show that an unknown pixel format is parsed as depth 0, yuv420p9le without explicit bit depth as 8, and 8-bit 4:2:2/4:4:4 layouts also take the same floor. These decoder layouts were not the conventional 8-bit 4:2:0 scope supporting the smaller margin.

Keep 640 MiB only for known conventional 8-bit 4:2:0 UHD inputs (yuv420p/yuvj420p/nv12/nv21, compatible depth). Unmeasured/unknown UHD precision or denser chroma keeps the existing conservative UHD10 768 MiB requirement. The 512 MiB HD floor and existing output-geometry constraints stay unchanged. This is an admission threshold, not an increase in RAM allocation or a foreground encode change.

## Controlled evidence

Actual extracted MediaProfile parser and optional floor functions, neutral FFprobe payload fixtures: unknown UHD, 9-bit UHD, UHD 4:2:2 and 4:4:4 went 640→768 MiB. Known 8-bit 4:2:0 and NV12 stay 640; known UHD10 stays 768; HD unknown stays 512. No production memory incident is claimed, and these numbers are requirements rather than measured process memory. Eight regression cases cover the four changed and four unchanged controls.
