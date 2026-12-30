# Wide source: measured prefilter and full AV1 quality holdout

![Actual wide source prefilter regression and full encoder comparison](../images/av1-wide-source-holdout.svg)

The exact 1920×800 H.264 8-bit 30 FPS family scales to 1728×720
under the current height-limited filter. The shared lossless prefilter
approach that helped landscape HD and portrait samples did not help
this wider output.

Neutral source SHA-256
`63d5f1a2fb4a354f033c205ce0e453cd0aee4f42122602547a6c0c6be362c487`,
offset3s, all120 decoded PTS and exact output packet signatures in both
routes. Native lossless sample + filtering per encoder took 20.160s;
shared prefilter 25.253s (+25.3%). Temporary sample grew from
19,227,416 to36,649,834 bytes; extraction peak RSS 123140→139676 KiB.
**Reject** the shared prefilter extension for this specific geometry.

## Independent full source test

New 30-second neutral wide H.264 source SHA-256
`5f70c2aad473cb32d4c862e7371850280d71fbd1666f0703a21849392f302044`,
exact900 decoded timestamps, pinned FFmpeg8.1/SVT4.3,
2 CPU affinity, effective x265 CRF26 LA14 G120, same filter.

| Encoder | Wall seconds | Peak process RSS KiB | Video bytes | Mean VMAF | SSIM | Cr PSNR dB | Weak frames |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| x265 CRF26 | 67.080 | 460780 | 8030288 | 93.954680 | 0.998359 | 41.090694 | reference |
| SVT P9 Q38 tune4 | 41.800 | 333184 | 7116977 | 93.077781 | 0.998211 | 39.095353 | 335/900 |

AV1 saves 37.7% encode time, 27.7% peak process RSS and 11.4% bytes but
decreases mean VMAF, SSIM and chroma fidelity. 24 of30 local VMAF
windows are lower and all30 Cr windows are lower. **No eligibility
expansion**. These are local synthetic measurements, not Railway
container peak or actual user videos. Preserve existing wide-source
memory floors and x265 fallback while researching another approach.
