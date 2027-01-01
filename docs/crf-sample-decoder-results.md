# Can the CRF preflight sample decode faster without changing encoded evidence?

Production twice logged **1/3 CRF samples completed, 90 s total budget**, followed by the normal HEVC fallback encode. This is not a failed encode. The existing one-thread sample path is intentionally bounded, and evidence is needed before expanding any allocation.

![Actual independent Roman camera sample still at 31 seconds](assets/crf-sample-roman-still.jpg)

Sources: [NASA MIRI cleanroom time-lapse](https://science.nasa.gov/svs/miri-instrument-install-time-lapse/) (silent, at 20.020s, 24000/1001) and [NASA Roman SCIPA HD time-lapse](https://science.nasa.gov/svs/roman-scipa-hyperwall-time-lapse/) (no sound, at 30s, 30fps); credit NASA Goddard, Christopher Gunn/USRA and Michael McClare/HTSI for MIRI, Sophia Roberts and Scott Wiessinger for Roman. Asset SHA-256: MIRI `22076f27f148ced666aa74d8a443765302c31bdd28aa0bf517a48cc393ede6e7`; Roman `ead311575e157e6e6f0d789a94cab400a58138e30b0c97b2c6431df89a420b5c`. The Roman source has no explicit SAR and remains **not qualified** for original-display AV1 quality trials. This is performance-only identity evidence; no aspect was invented.

Paired video-only 5s offline x265 fast/Q26, sample LA10/frame1/lookahead1, fixed 720p Lanczos + hqdn3d, output threads1, filter threads1, native source timestamps and verified color. Two pinned local CPU cores. Peak RSS is the child-process measure, not Railway total.

![Measured CRF sample time and peak child RSS](assets/crf-sample-decoder-results.svg)

| Trial | Seconds | Peak RSS (KiB) | File bytes | Video packet/decoded evidence |
|---|---:|---:|---:|---|
| MIRI pool none | 19.481 | 331,920 | 576,039 | reference |
| MIRI pool 1 | 24.937 | 332,948 | 584,724 | changed |
| MIRI pool 2 | 18.462 | 332,348 | 584,724 | changed |
| MIRI decoder1 rep1 / rep2 | 20.057 / 18.799 | 332,084 / 332,088 | 576,039 | exact |
| MIRI decoder2 rep1 / rep2 | 18.457 / 18.424 | 338,124 / 338,576 | 576,039 | exact |
| Roman decoder1 | 23.744 | 337,388 | 524,749 | reference |
| Roman decoder2 | 19.909 | 342,576 | 524,749 | exact |

- Pool2 was only ~5.2% faster on the one MIRI run, but video packet and decoded-frame hashes changed and file grew 1.508%; pool1 was slower. **Do not change pool configuration.**
- Decoder2 only kept file bytes, video payload, every packet size/hash/timestamp and every decoded frame hash exactly equal within both sources (120 MIRI, 150 Roman frames). MIRI median 19.428→18.441s (~5.1% faster) with ~6MiB higher child peak; Roman 23.744→19.909s (~16.2% faster), +5,188KiB peak.
- No guarantee that this resolves a 90s budget on a slow source, and no cgroup admission claim. Retain current safeguards and fallback. A decoder-only candidate needs verified cgroup headroom and full independent safety tests before opt-in runtime adoption, not a globally increased thread count.

[Machine-readable actual measurements and exact witness hashes](crf-sample-decoder-results.json). No code/preset/threshold/deployment changes.
