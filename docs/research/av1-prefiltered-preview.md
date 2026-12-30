# Reuse a lossless prefiltered source for the adaptive AV1 preview

![Before and after source-probe pipeline with measured elapsed time and memory](../images/av1-prefiltered-preview.svg)

The original report-only preview accepted only native 720p-or-less input.
Repeatedly filtering a temporary 1080p source would increase work. For the
independently measured H.264 8-bit 1080p landscape 25/30 FPS family, extract
one lossless prefiltered 720p FFV1 sample and compare both encoders against
those exact pixels. Use passthrough cadence, demux timebase, independent
decoded-timestamp witnesses, bounded subprocesses and the existing memory
admission floor. No active codec selection or quality threshold changes.

## Real local evidence

Two synthetic neutral samples were measured on pinned FFmpeg 8.1 / SVT-AV1
4.3 under two CPU affinity, with the same effective x265 CRF26 and SVT P9 Q38
recipes. Both resulting video packet signatures and every decoded timestamp
were **exactly identical** to the unshared-filter route, for each codec.

| Source | Original elapsed | Prefiltered elapsed | Original extract peak | Prefiltered extract peak | Aligned frames |
| --- | ---: | ---: | ---: | ---: | ---: |
| 1080p30 (offset 9s) | 21.952s | 20.402s | 155200 KiB | 129380 KiB | 120 |
| 1080p25 (offset 6s) | 17.274s | 17.138s | 152324 KiB | 128128 KiB | 100 |

Original source SHA-256:
- 30fps: `35f1a6e9146e10ff6b988f32002134dcad6f4c67c0674f8e7ab932834462e45d`
- 25fps: `343b0c553f3f7b40462d43ef750012f8a80c2fd66384df577dd7ba338a63d38a`

For a separate 1080p30 four-second window at offset 3, the paired PSNR
stats files matched byte-for-byte between the original filtered-source graph
and reused prefiltered source graph (120 frames per output). Scout time
3.99 → 3.77s, peak process RSS 121152 → 108636 KiB. Reference stats SHA-256
`f5e41973d14e060a15e4dc1011b6343291c2095ecbd25ab640f168cafb0c4930`,
candidate `eb9ac3059a437af50c83da71670856aa8216848a8fb022bf338a0e1e93528219`.

The actual local report path was exercised with genuine encoding, decoding
and PSNR, known neutral source metadata and simulated 512 MiB headroom
(the production admission guard remains intact). It rejected the first sample:
size −27.9%, 8.79s → 4.69s, but worst local Cr PSNR −1.67 dB.
The complete preview took 26.1s. This is **not** production validation
and cannot admit a codec. Continue to demand full fidelity evidence and
retain x265 fallback.

See also: [measured portrait 1080×1920 preview, exact aspect and packet equivalence](av1-portrait-adaptive-preview.md).

See also: [wide source holdout where prefilter did not pay off](av1-wide-source-holdout.md).
