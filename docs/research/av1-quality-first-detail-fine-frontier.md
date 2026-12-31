# Quality-first fine frontier: original-scale detail and compression

![Measured strict quality-size results](av1-quality-first-detail-fine-frontier.svg)

![Actual neutral decoded identical crop sheet](av1-quality-first-detail-fine-frontier-actual-crops.svg)

**Research only.** Same deterministic 24s 1080p30 grid/text/motion recipe as the initial study. Container checksum differs due mux metadata; both x265 reference packet signatures, video-only byte counts and all five mean metrics exactly match the prior run. Full source packet signature 08c964a84e94387b2c306c94fda95e0d3b54fae384490a798df6622b578fbcec is recorded, 720 exact decoded PTS and 1280×720 square-pixel 10-bit 4:2:0 output for all encodes. Quality measured against original decoded source scaled with Lanczos only, all 720 frames, not the filtered input. No denoise in candidates. 3/8 strict comparisons pass. Speed is reported as a tradeoff, not a gate. Actual crop PNG pixels embedded losslessly in SVG, two-times display.

| Candidate | Bytes | VMAF | SSIM | Y/Cb/Cr PSNR | Seconds | Peak FFmpeg KiB |
|---|---:|---:|---:|---|---:|---:|
| x265-Q26-standard | 3,618,055 | 94.289581 | 0.995655 | 41.0247/40.1174/38.8387 | 37.824 | 385,924 |
| x265-Q28-standard | 2,591,721 | 93.108080 | 0.994076 | 39.9131/39.0083/37.6863 | 35.912 | 368,128 |
| AV1-P5-Q35-T1-QPC3-off | 3,318,851 | 96.325828 | 0.996998 | 43.0619/41.7683/40.1120 | 51.259 | 337,184 |
| AV1-P5-Q38.5-T1-QPC3-off | 2,123,600 | 95.456077 | 0.996494 | 42.0784/40.8865/38.8471 | 46.892 | 336,868 |
| AOM-CPU6-Q28-off | 2,170,441 | 94.311726 | 0.996750 | 41.0652/40.3100/38.4097 | 111.245 | 280,280 |
| AOM-CPU6-Q26-off | 3,625,626 | 95.335952 | 0.997172 | 42.0806/40.9656/39.7811 | 120.745 | 280,472 |

## Relative to x265-Q26-standard

| Candidate | Bytes Δ | Mean VMAF Δ | Worst 1s VMAF Δ | Weak | Negative 1s V/S/Y/Cb/Cr | Gate |
|---|---:|---:|---:|---:|---|---|
| AV1-P5-Q35-T1-QPC3-off | -8.270% | +2.03625 | +1.82393 | 0 | 0/0/0/0/0 | PASS |
| AV1-P5-Q38.5-T1-QPC3-off | -41.305% | +1.16650 | +0.82979 | 0 | 0/0/0/0/10 | REJECT |
| AOM-CPU6-Q28-off | -40.011% | +0.02215 | -0.85066 | 29 | 14/0/15/10/19 | REJECT |
| AOM-CPU6-Q26-off | +0.209% | +1.04637 | +0.28813 | 0 | 0/0/0/0/0 | REJECT |

## Relative to x265-Q28-standard

| Candidate | Bytes Δ | Mean VMAF Δ | Worst 1s VMAF Δ | Weak | Negative 1s V/S/Y/Cb/Cr | Gate |
|---|---:|---:|---:|---:|---|---|
| AV1-P5-Q35-T1-QPC3-off | +28.056% | +3.21775 | +2.92404 | 0 | 0/0/0/0/0 | REJECT |
| AV1-P5-Q38.5-T1-QPC3-off | -18.062% | +2.34800 | +1.99048 | 0 | 0/0/0/0/0 | PASS |
| AOM-CPU6-Q28-off | -16.255% | +1.20365 | +0.31752 | 0 | 0/0/0/0/0 | PASS |
| AOM-CPU6-Q26-off | +39.893% | +2.22787 | +1.36975 | 0 | 0/0/0/0/0 | REJECT |

AOM CPU6 tested with lag=8, row-mt=1, output threads=2, SSIM tune. Existing actual 1 GiB cgroup governor forces row-mt=0/filter threads=1; independently validate the governed command before any proposal. None of these local passes implies general source fidelity, safe Railway headroom, or live activation. [Raw rows and prior reference provenance](av1-quality-first-detail-fine-frontier.jsonl).

**Interpretation.** SVT P5 Q35 without denoise passes Q26 with 8.270% smaller output and +2.036 mean VMAF; Q38.5 without denoise passes Q28 with 18.062% smaller output and +2.348 mean VMAF, but fails Q26 chroma fidelity (10 negative Cr windows). AOM Q28 off passes Q28 but is worse on both size and VMAF than the initial standard-denoise AOM Q30 on this particular source; AOM Q26 off has no weak/negative windows against Q26 and +1.046 VMAF but is 0.209% larger, so it is rejected size. SVT Q35 off is the stronger quality-size candidate against Q26 here. The previous AOM Q30 standard Q28 pass requires actual cgroup-equivalent row threading and independent validation.
