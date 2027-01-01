# Original-display resolution retention proof

**Report-only helper.** A 900p AV1 sample is compared against the current measured x265 Q28/LA12 720p reference on the original 1080p display, not a 720p reference canvas. This is not an encoder selector, production preset or deployment.

![Measured resolution retention proof](av1-resolution-retention-proof.svg)

## Controlled FFmpeg proof

Both four-second, 30 fps windows use pinned FFmpeg 8.1.3 / SVT-AV1 4.3, two lab CPU cores, and neutral generated H.264 fixtures. No private source media was used. The source/stage decoded frame SHA-256 sequence was independently collected before comparison; the final helper also requires exact equality of both sequences and both original/stage decoded timelines. The BT.709 holdout used the previous prototype with the same checks performed explicitly by its caller. The reference and candidate have 120 exactly matched normalized decoded PTS. Source/stage/encode dimensions, precision, square pixels, and known color metadata are checked by the helper.

| Sample | x265 720p bytes | AV1 900p bytes | byte delta | VMAF v0/v1 mean delta | weak frames (both models) | negative metric-second cells | peak child MiB | decision |
|---|---:|---:|---:|---:|---:|---:|---:|---|
| C: untagged neutral pan | 485,559 | 366,577 | -24.504% | +5.594 / +4.155 | 0 | 0 | 529.4 | full_sample_passed |
| B: explicit BT.709 holdout | 789,657 | 710,874 | -9.977% | +7.674 / +5.614 | 0 | 0 | 492.4 | full_sample_passed |

Reference: x265 fast, Q28, 720p, Lanczos + hqdn3d, pools=2, frame-threads=1, lookahead=12. Candidate: SVT-AV1 P4, Q43.75, 900p, Lanczos, LP1, LA8, H4, Tune1, QPC3, LumaBias10 with the existing low-memory command bound. Both encoded samples are 10-bit.

## Guard and limits

- Fixed 1920×1080 original-display canvas; the per-role CAMBI metadata explicitly uses 1280×720 or 1600×900 (10 bit). Both VMAF models run separately; their shared spatial metrics must agree exactly for every frame.
- The existing strict five-metric, dual-model, full-reference banding and exact size gates remain active; mean quality alone cannot override a weak frame or negative local window.
- The caller still owns source identity, collection of the independent lossless pixel and PTS witnesses, bounded stats reads, subprocess deadlines, exact sample bytes and disposable memory admission. This helper is not a runtime entry point. Do not use it without these witnesses or bypass the existing >720p conservative headroom floor.
- These are short, controlled video-only measurements, not aggregate Railway RAM, production throughput, or evidence for every source family. The extra display pixels are meaningful only under strict original-display fidelity and byte checks. Research wall time is intentionally secondary to verified quality/compression.

Local verification: 132 focused tests passed with strict ResourceWarning and PytestUnhandledThreadExceptionWarning; changed-file CI Ruff checks passed.

## Reproducibility

### C: untagged neutral pan
- Source SHA-256: `abb8175ca9d161d79caf9e054f316051bb8b6acd33c29e851d5b0054351243a1`; window 16s through 20s.
- Combined 120 matching decoded pixel hashes: `ece94f8a01cc8233ce4f5ea242b50f7ce174a6e9558c8e4347c3af3a06872192`.
- Encode wall time: x265 9.380s, AV1 25.030s.
- Full-reference CAMBI mean/worst-second delta: 0.0, 0.0.
- reference-retention-vmaf0.json: `5d6885c2ab38b2236d29fc8028ad5b3f0f4bac0eeb2ad86acbf75338b3eb3b68`
- reference-retention-vmaf1.json: `6ab778b126e127bef16ac3ce12d9e7c583d5b0c0146b1ba0a9a715944386afad`
- candidate-retention-vmaf0.json: `1dabca01bc918cbc2257fe3b12e0a8e103d0ed5960b54910ace05ba1a1961c67`
- candidate-retention-vmaf1.json: `223b8279f3bd84bef479c6036f6ddd5be57cf9461ac530b50231279ae31705c9`

### B: explicit BT.709 holdout
- Source SHA-256: `3d9f47afceea5896d011a08bd5489d96ec6738a111c45779c8c5a1ed579cb60c`; window 24s through 28s.
- Combined 120 matching decoded pixel hashes: `9a1282317981db75f326f5484400269afd4de7e6a1f5d006ef09b6e24b2a86fd`.
- Encode wall time: x265 13.000s, AV1 47.925s.
- Full-reference CAMBI mean/worst-second delta: 0.0, 0.0.
- reference-retention-vmaf0.json: `583eeedeeed18969cd63c1ac72c891a028495aea63b129305cae2d2de14c21a7`
- reference-retention-vmaf1.json: `979decffa4df0d3fc4754f178b68389b0818374eb4ff741d0aae7f3f37d584c4`
- candidate-retention-vmaf0.json: `e5fbb43406a4bc411cf083c7097c35282598703ae4875e66f1c483d072963ed0`
- candidate-retention-vmaf1.json: `30490c225950f6de2784d7e5adfd5160d67efa3b9bda91f4c71489d9e76a8d8d`

The final witness-guard replay of C had exactly the same source/stage pixel hashes, three output packet signatures (stage/reference/candidate), encoded byte counts, and entire parsed decision report as the earlier prototype. Raw libvmaf JSON byte hashes differ between runs; the hashes listed above identify the actual captured run, not a claim of byte-identical raw stats.
