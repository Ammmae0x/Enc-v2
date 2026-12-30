# Measured portrait AV1 adaptive preview

![Illustrative aspect-ratio diagram and measured portrait preview speed and memory](../images/av1-portrait-adaptive-preview.svg)

Two independent generated 1080×1920 H.264 8-bit 30 FPS clips demonstrated
that the lossless prefilter approach also preserves the exact encoded packets
for the narrow portrait source family. The scaler's observed output is
**406×720 sample pixels** with **405:406 sample aspect ratio** (SAR), which
preserves exactly **9:16 display aspect ratio** (DAR). Treating the samples
as square pixels would be incorrect. The new report-only route verifies the
exact SAR on the prefiltered FFV1 sample, x265 reference and SVT candidate
before comparing; the scout rejects mismatched SAR or native portrait
inputs outside its tested prefiltered scope.

| 1080×1920 neutral clip | Old total sample+pair wall time | Shared prefilter wall time | Extract peak old → new (KiB) | Exact packets/PTS |
| --- | ---: | ---: | ---: | --- |
| 1, offset 3s | 13.367s | 8.346s | 154148 → 93256 | both codecs / 120 |
| 2, offset 5s | 12.254s | 7.806s | 153824 → 92260 | both codecs / 120 |

Source SHA-256 values:
- `8a7703bebd0b3697793228daf092beb3302847de033150c1d6abc87c3013f3a7`
- `0878ed1dd9da5c4bca3a09b731401762425fa045be8d848463128d29d1ee1f89`

A separate 30 FPS portrait window confirmed shared PSNR stats files
were byte-identical (120 frames each), time 1.713 → 1.334s and peak RSS
75068 → 64524 KiB. Reference SHA-256
`95c7ec9bad5e6b7995c6d42398c36e23a108cfc56f1a55d33f71251f29e3311b`;
candidate SHA-256 `47adab81b223d3891a41fca9d0840227943f726f5637babbed2386ca067339f0`.

A third actual neutral portrait preview with the SAR witness in place
rejected the first window on size: x265 164605 bytes vs AV1 173712 bytes
(+5.53%), 2.849s vs 1.908s encode, 8.276s total preview. Its FFmpeg
extraction, rate/geometry witnesses and encodes ran locally with simulated
headroom/preflight and known source metadata; it did not admit or activate
AV1. The two paired sample sequences likewise produced larger AV1 outputs.
No production codec selection, fallback or admission floor is changed.
