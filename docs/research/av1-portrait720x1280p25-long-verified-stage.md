# Verified long 720×1280p25 portrait full preview stage

![Measured full path comparisons](av1-portrait720x1280p25-long-verified-stage.svg)

**Report-only coverage expansion.** Two neutral synthetic 64 s sources (testsrc2 motion and testsrc distinct, contrast .74 / brightness −.04 from seconds 12–47, noise seed99127) encoded in 8-bit H264 ultrafast CRF20 GOP100, stream-looped and truncated to 600 seconds. Verified actual input raw and flattened metadata: integer25, progressive square pixels, 720×1280, zero start, one non-attached stream, tv/left and absent color tags. Each of six seeks (90/300/510 × two sources) uses cap720 Lanczos+hqdn3d to create a 406×720 SAR405:406 10-bit stage. The H.264 lossless stage uses the existing SHA-256 pipeline to verify **all 100 raw pixel hashes and normalized timestamps** before any comparison. Reference x265 fast CRF26 LA14 FT2 and actual bounded P8/Q43/T4/QPC0 LP1 H4 LA8 (GOP100). Pixel-exact stage parity, not AV1 admission.

| Family/seek | FFV1 full (s) | Verified H264 full (s) | Faster | Packet/bytes/PTS/metric parity | Early size/speed gate |
|---|---:|---:|---:|---|---|
| A-motion 90s | 12.462 | 9.141 | 26.65% | exact | scout |
| A-motion 300s | 12.384 | 9.002 | 27.31% | exact | scout |
| A-motion 510s | 12.086 | 8.942 | 26.01% | exact | scout |
| B-distinct-pattern 90s | 9.936 | 7.979 | 19.69% | exact | scout |
| B-distinct-pattern 300s | 9.865 | 7.898 | 19.94% | exact | sample_size |
| B-distinct-pattern 510s | 9.697 | 7.934 | 18.18% | exact | scout |


Each lab path includes stage creation/witness, two encoded output witnesses, paired PSNR and independently computed all-frame VMAF/float SSIM/PSNR Y/Cb/Cr metric hashes. Actual preview may reject before quality evaluation on larger or slower output. Identical output bytes, encoded packet signatures, 100 exact normalized decoded PTS, paired PSNR stats and full metric rows across both paths; same size/speed gate. Full laboratory path was 18.18–27.31% faster. Stage creation itself is not uniformly faster: most of the win arises from subsequent decoding/comparison. Source SHA-256 and exact source metadata are preserved in the raw rows. Local process memory, not Railway cgroup; no resource floor changes.

Permit the existing verified H.264 stage only for the exact 720×1280 integer25 H2648 full preview with actual visual duration at least 600s, zero origin and the measured P8/Q43/T4/QPC0 proposal; quick/short, nonzero origin, raw rate conflict, unsupported metadata and 540×960p25 remain unqualified. The existing integer30 720×1280 / 540×960 proposals are unchanged. The source-specific candidate is only evaluated by the existing strict gates; these results are not full-video quality proof.

[Exact eighteen measured rows](av1-portrait720x1280p25-long-verified-stage.jsonl).
