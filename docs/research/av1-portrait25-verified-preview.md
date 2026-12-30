# Verified 25fps portrait preview coverage

![Measured actual preview comparison](av1-portrait25-verified-preview.svg)

## Qualification boundary

The report-only adaptive AV1 preview previously did not accept 25fps portrait inputs. This adds narrow coverage for **exact 25/1** 1080×1920 H.264 8-bit 4:2:0 square-pixel progressive sources, with a single non-attached video stream, limited range, left chroma location, no declared color matrix/primaries/transfer, no rotation/HDR, and matching normalized and primary raw nominal and average rates. Unlike existing portrait rates, this new family requires the independently verified lossless H.264 route; unverified metadata or a nonzero/unknown source origin returns unmatched before allocating any stage. There is no broad FFV1 fallback for previously unsupported 25fps sources.

The shared intermediate is 406×720, SAR405:406 (exact DAR9:16). All **100** raw 10-bit 4:2:0 frame hashes (876,960 bytes per frame) must match the independently decoded stage with exact normalized PTS at 25/1. Both output metadata and decoded PTS are checked before comparison. Existing 30/29.97 portrait and landscape paths retain their prior rules. Existing size/speed/quality gates and the CRF26 reference/Q38 proposal are unchanged. No production codec/preset setting, queue, deploy or auto-selection change.

## Actual report-only entrypoint results

FFmpeg 8.1.3, SVT-AV1 4.3.0, two-CPU affinity, actual low-memory governor with modeled 1 GiB cgroup headroom. Three neutral 32-second sources, `testsrc2`/`testsrc` at 1080×1920/r25, H.264 ultrafast CRF20, `setsar=1`, GOP100 and two threads; third includes mixed contrast/noise. The FFV1 route is an explicitly forced **hypothetical lab comparator**, not a prior supported production path. Each source uses the same Q38/CRF26 pair, same four-second window and strict size gate. Actual new route retains identical bytes and size rejection compared to the comparator.

| Source | Forced FFV1 lab | Verified H.264 | Time saved | x265 bytes (both) | AV1 bytes (both) |
|---|---:|---:|---:|---:|---:|
| Motion | 7.324 s | 4.881 s | 33.4% | 167,378 | 167,562 |
| Distinct pattern | 3.917 s | 3.508 s | 10.4% | 27,198 | 29,270 |
| Mixed contrast/noise | 8.259 s | 5.441 s | 34.1% | 169,580 | 172,423 |

Two separate 8-second neutral sources extracted at 4s forced full metrics beyond their unchanged size rejection, as diagnostic evidence only. Motion 12.580→9.019s (28.30% less time), distinct pattern 8.623→7.338s (14.90%). For both, exact 100 source and decoded raw hash rows/normalized PTS, packet signatures for both codecs, each output byte count, paired PSNR logs and independent full frame-metric JSON hashes matched between stages. This is equivalence of the comparison evidence, not proof the proposed AV1 recipe outperforms x265, nor a production performance claim.

## Regression protection

Tests require exact 25fps primary metadata, 100 witness rows and geometry/SAR, no altered/missing hash, wrong cadence or output metadata, and clean cancellation. Local isolated actual entrypoint fault injection passed six cases plus five exact scope/nonzero-origin rejection cases before allocation. The GitHub suite checks the integrated repository behavior.
