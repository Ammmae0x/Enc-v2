# Direct seek adaptive preview (native HEVC10)

![Measured direct seek sample performance](../images/av1-direct-source-preview.svg)

When evaluating a source family already supported by the report-only quick
adaptive preview, a lossless temporary FFV1 clip can be expensive. For verified
zero-origin, square-pixel progressive native 1280×720 HEVC 10-bit 24 FPS
sources of at least 45 seconds, the preview may seek the original directly. The initial quick-only change was
subsequently extended to full sampled metrics after independent evidence:
[full direct fidelity validation](av1-direct-full-fidelity.md).

| Neutral source / offset | Staged sample + pair + witness (s) | Direct (s) | Time saved | Output packets and 96 PTS |
|---|---:|---:|---:|---|
| A / 6s | 16.202 | 9.494 | 41.4% | exact for both codecs |
| A / 22s | 14.703 | 9.075 | 38.3% | exact for both codecs |
| B / 9s | 16.333 | 9.736 | 40.4% | exact for both codecs |
| B / 30s | 15.108 | 9.421 | 37.6% | exact for both codecs |

Source A SHA-256: `07c65da2d635cb7c84dfd2e1b010363ea04b6a1cfb5705ae01175bc0aa5cc98c`.
Source B: independent neutral mixed-motion 60-second HEVC10 input.
Pinned FFmpeg 8.1 / SVT 4.3, 2 CPU affinity, effective x265 CRF26 LA14,
AV1 P9 Q36 tune4. Source and outputs are synthetic neutral media.

On A/6s, the paired PSNR graph with direct source input (`-ss 6 -t 4 -i`)
produced identical 96-row stats files to the original staged input:
reference SHA-256 `46af8945b93a63cf41a7c31c721bc28ad58c429642b605355d7a49ad6c4790d4`,
candidate SHA-256 `3a636812cf8e336e7e07e46beb4a7c4c7b0f0220b855dc069e4cdeb0dd9382d7`.
Scout time 2.745 → 1.354s; peak RSS 121036 → 139316 KiB.
Individual encoder peak RSS increased modestly (x265 368112 → 373676 KiB,
AV1 243816 → 256696 KiB); the existing 512 MiB raw encode floor and 320 MiB
scout floor remain. These are local process measurements, not Railway total
memory.

## Boundaries

- Probe only the four-second decoded interval with a bounded seek and
  require the actual source clock origin to agree to within 1ms, all 96
  timestamps and the exact native measured geometry. If seek evidence is
  unavailable, use the existing lossless staging path. Never retry an
  unsuccessful encode.
- Independent output-witness alignment, sample-size, speed, net-time and
  paired PSNR gates remain. Unsupported geometry retains staging.
- Integrated local quick preview exercised direct source and size rejection
  on A (10.157s); direct source and local chroma rejection on B (11.297s).
  The integration harness used simulated 512 MiB raw headroom with real
  FFmpeg/FFprobe; not a Railway validation.
- This change makes optional evaluations cheaper, not AV1 production
  admission. No active preset or encode settings are modified.


See also: [native H.264 720p30 direct quick preview, with full mode staged](av1-direct-h2648-720p30.md).
