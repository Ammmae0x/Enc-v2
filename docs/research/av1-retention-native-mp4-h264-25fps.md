# Native 1080p25 H.264 MP4 retention: exact clock and separate payload accounting

**Scope:** Report-only opt-in. No production encoder, default preset, RAM floor, or deadline changes.

`/crftest retention --offset 16 --container mp4 --fps 25 --reference q26-la14 --candidate q40`

Unlike 30fps, 25fps is already exactly representable in the original MKV millisecond timebase. This option extends the explicit MP4-to-MP4 report's **complete selected video-packet byte gate** to measured native H.264 8-bit, 1920×1080, 25fps, progressive square-pixel sources with complete native color metadata. It still requires exact integer native clock, 100-frame source/FFV1 pixel equality, equivalent display/color tags, and both file and payload checks. A candidate must also pass every strict local quality and banding gate. Never infer missing color tags or automatically qualify other sources.

![Measured native 25fps file and packet comparisons with strict sample decisions](av1-retention-native-mp4-h264-25fps.svg)

## Measured integrated results

Two authored, silent, independent flat-art motion windows (not natural footage or production video) and one detailed test pattern were independently staged from actually encoded H.264 source at 1080p25 (native timebase 1/90000), explicit TV/BT.709, yuv420p. The authored source metadata was declared in the generation recipe, not inferred in the bot. The first flat clip was measured at offset 0; the independently authored second clip was concatenated after it and measured at native offset 4. All candidate runs fixed the same profile: AV1 P4 Q40 at 900p versus the currently observed x265 Q26/LA14 reference recipe at 720p, with two metric workers.

| Metric | Flat art A, offset 0 | Independent flat art B, offset 4 |
|---|---:|---:|
| Source/stage/outputs exact native frame clock | 100/100 | 100/100 |
| Complete MP4 file size | 33,462 → 16,666 B (−50.19%) | 39,559 → 19,062 B (−51.81%) |
| Complete video packet bytes | 28,969 → 15,403 B (−46.83%) | 35,066 → 17,799 B (−49.24%) |
| Mean VMAF V0 / V1 | +1.885 / +2.853 | +2.868 / +2.696 |
| Weak frames / negative one-second quality windows | 0 / 0 across both models and all six metrics | 0 / 0 across both models and all six metrics |
| FR CAMBI maximum local increase | 0 | +0.01673876 (positive in all 4 windows) |
| x265 / SVT encode seconds | 9.402 / 14.523 | 11.632 / 23.988 |
| Complete report seconds (all 4 metric operations) | 99.429 | 119.495 |
| Largest measured local child RSS | 527,284 KiB | 518,132 KiB |
| Strict decision | **PASS sample only** | **REJECT — local banding** |

The detailed 1080p25 grid/motion fixture did not finish: its exact native source/stage clock and pixel preparation and x265 reference completed, but the SVT-AV1 Q40 candidate exceeded the unchanged 80-second encode deadline (80.102 s), and total attempt was 128.130 s. It returned incomplete, released the media semaphore, and removed the temporary workspace. No size or quality result is attributed to the incomplete candidate. This is explicit evidence against a universal profile or a speed claim. The 210-second overall report deadline and individual floors/caps are unchanged.

## Independent offset and container proof

For the independently authored second clip, the selected source window and MP4 FFV1 stage emitted **byte-identical 100-row SHA-256 framehash manifests** (SHA-256 `81e953f53bef41b0c1067bbcee08a2d95e842ba02fdcebab6171a4d4bbca6fd0`). Exact relative frame PTS: 0 through 99/25 seconds, no decimal-timestamp tolerance. Independently remuxing the authored second source, FFV1 stage, x265 output, and AV1 output into MKV verified all 400 decoded-frame hashes, all 400 packet hashes and sizes, and exact 25fps PTS unchanged under the 1/1000 versus 1/90000 timebase. The source and stage raw frame witness also matched. MKV and MP4 file overhead differed, while complete video payload stayed equal:

| Holdout role | MP4 file bytes | MKV file bytes | Identical video payload bytes |
|---|---:|---:|---:|
| Independent source | 34,251 | 33,752 | 32,272 |
| FFV1 stage | 1,401,742 | 1,402,150 | 1,400,413 |
| HEVC reference | 39,559 | 38,955 | 35,066 |
| AV1 candidate | 19,062 | 19,161 | 17,799 |

Thus the holdout rejection is a real local banding result, not a container-overhead artifact. Q40 remains report-only; passing A does not validate B, other source styles, or whole-video production encoding.

Validation: 275 isolated actual focused fixture cases passed, 6 environment-dependent cases omitted from the isolated harness; full dependency-backed CI is required before merge. No production deploy. The lab used FFmpeg 8.1.3/SVT-AV1 4.3, two pinned local cores; child RSS is not Railway aggregate memory. [Exact measurements, native-clock and byte witnesses, and authored fixture recipes](av1-retention-native-mp4-h264-25fps.json).


See the separately scoped [Q38.5 quality-margin comparison](av1-retention-native-mp4-h264-25fps-q385.md): two controlled windows passed, including the Q40 holdout's banding rejection. Q40 remains a separately evaluated explicit option, and neither profile is a global preset.
