# Explicit native HEVC 10-bit 24fps MP4 retention

The exact rational-clock MP4 report is extended to one independently measured existing native source profile: 1920×1080 HEVC 10-bit 24fps, square pixels, complete TV/BT.709 color declarations and no display transform. No automatic cadence/profile or codec selection, no changes to default MKV, no new production preset.

`/crftest retention --offset 16 --container mp4 --fps 24 --source-profile hevc10 --reference q26-la14`

![Measured true 10-bit native clock and rejected quality result](av1-retention-native-mp4-hevc10-24fps.svg)

## Exact native proof and fixed-recipe comparison

A controlled silent true 10-bit raw YUV moving-line/gradient fixture was generated directly (not an 8-bit padded source) and encoded to native HEVC10 1080p24 MP4 with declared TV/BT.709 and 90 kHz track time base. The first decoded 10-bit frame's lower-two-bit histogram [780702, 778583, 780737, 770378] across all 3,110,400 samples shows nonzero low-order precision. Source native decoded range 99…688. Exact FFV1 10-bit stage matched all 96 original pixel SHA-256 hashes and rational i/24 PTS; its 8,659,296 B stage has explicit color/SAR unchanged. Both HEVC 720p reference and AV1 900p candidate have exactly 96 decoded integer clock positions × time base and explicit color continuity.

- Source SHA-256: `ed408e249cac3c9f8aa52a1271734ae8566fd8df49921c79f2f0333734c51e76`
- Stage SHA-256: `83da626826bd7dcc204b5eed52cb819a6b5e44a90b6da41e4d229aeae4f7e48b`
- Exact source/stage pixel-clock witness: `4be2b6f39a58d4b8625b44dfa35cc99d09a82afadb80d9f31890004187a11985`
- Candidate: existing P4/H4 Q43.75 900p; reference: existing x265 fast Q26/LA14 720p; no new recipe/tuning.

| Metric | x265 reference | AV1 candidate |
| --- | ---: | ---: |
| MP4 bytes | 62,212 | 32,630 (−47.550%) |
| Video packet bytes | 57,773 | 31,383 (−45.679%) |
| Mean VMAF v0 / v1 delta | — | +11.168240 / +9.131462 |
| Weak frames v0 / v1 | — | 0 / 0 |
| Negative spatial metric windows | — | 0 |
| FR CAMBI mean delta | — | +0.3145466146 |
| Worst FR CAMBI local window | — | +0.3722869167 |
| Positive FR CAMBI windows | — | 0, 1, 2, 3 |
| Strict conclusion | — | REJECT (banding) |

All quality deltas and banding measurements were paired against the exact same native display stage. Large mean VMAF and compression gains **do not** override the positive banding windows. This report does not qualify the source or any general encoder setting for production.

## Actual bounded local orchestration

The patched explicit MP4/HEVC10/24fps report-only orchestration ran locally on two pinned cores with FFmpeg 8.1.3 / SVT4.3 and default two VMAF workers. It completed all operations within **126.711 s** of the unchanged 210 s global stage deadline; all four metrics finished under their original individual 35 s cap. Largest media-tool child was 528,384 KiB (not the Railway cgroup aggregate). The entire report reproduces the independent one-worker offline quality decision in seven selected detailed fields exactly, both file and packet sizes identical; it correctly rejects banding. Workspace and semaphore released after the report. The local runner instrumented actual media commands and enforced timeouts, not Railway admission or the small-container rewrite.

The existing private FFV1 10-bit stage decoder allowance of two threads is applied only to that stage's clock/profile witness; source and encoded output clock probes remain one thread. The extra decoder witness is strictly scoped to HEVC10 24fps, no source window offset, actual FFV1 1920×1080 yuv420p10le. Source-stage 60 s, encode 40/80 s, metrics 35/55 s, full 210 s, existing raw memory floors unchanged. The independent offline one-worker candidate primary metric took 59.641 s, beyond the explicit one-worker cap of 55 s; no cap is relaxed to hide a timeout. Default two workers completed this measured sample, not a guarantee for arbitrary footage.

[Exact local native proof and completed report JSON](av1-retention-native-mp4-hevc10-24fps.json). The authored synthetic fixture's frames are streamed as 10-bit YUV without storing raw video, explicit VUI authored as BT.709, then the MP4 time base is 1/90000. The measured clock path uses integer PTS × declared time base (every 3,750 ticks at 24fps), no rounded timestamps. Unsupported source profiles, malformed clocks, incomplete packet evidence or timeouts fail closed. No production deploy/preset change.
