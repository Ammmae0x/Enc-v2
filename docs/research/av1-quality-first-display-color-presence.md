# Quality-first display-color presence witness

![Actual metadata-only RGB conversion and qualification controls](av1-quality-first-display-color-presence.svg)

The existing shared scout rejects explicit contradictory color tags but intentionally allows missing metadata for ordinary rejection evidence. For quality-first, a known original matrix, range, transfer or primaries must survive staging and both encoded outputs; a known stage declaration must survive both encodes. If source and stage are unknown, the output declarations must agree in presence as well as value. Unknown source tags themselves are not asserted to be verified.

**Measured neutral control:** remove only the matrix tag from a lossless BT.709 320×180 FFV1 sample, with other metadata unchanged. All 96 native YUV frame hashes match exactly. The metadata-aware RGB conversion changes 57,504 of 57,600 pixels in the shown frame, mean absolute RGB difference 1.677/23.224/1.141. The raw VMAF graph also detects metric differences (mean VMAF 99.253233, PSNR Y 25.753071), so this is not a claim of a full quality false pass. It demonstrates why missing known display information should be called inconclusive before quality metrics are presented.

The actual metadata case still passes the ordinary compatibility check before/after; the new quality-first check declines it. Twelve lost-tag controls and six valid/invalid presence controls verified; twelve existing explicit-conflict checks unchanged. The adaptive preview reports `display_color_unverified` without launching scout/full metrics. No preset, production encode or thresholds changed. [Raw evidence](av1-quality-first-display-color-presence.json).
