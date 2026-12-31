# Independent quality-first governed holdout: original-scale detail and compression

![Measured strict quality-size results](av1-quality-first-detail-independent-governed.svg)

![Actual neutral decoded identical crop sheet](av1-quality-first-detail-independent-governed-actual-crops.svg)

**Research only.** New distinct 24s 1080p30 panned low-contrast grid/texture source, generated independently of the original grid/text benchmark. New x265 references measured on this exact source; no reused reference. Full source packet signature 22f9d33a278c15a774dcbdbae690ea50bbac842d023ad9449c6872ff5dae7fb5 is recorded, 720 exact decoded PTS and 1280×720 square-pixel 10-bit 4:2:0 output for all encodes. Quality measured against original decoded source scaled with Lanczos only, all 720 frames, not the filtered input. SVT candidates omit denoise; AOM uses standard denoise and exact current cgroup governor command with controlled 1 GiB/2-vCPU snapshot. 0/6 strict comparisons pass. Speed is reported as a tradeoff, not a gate. Actual crop PNG pixels embedded losslessly in SVG, two-times display.

| Candidate | Bytes | VMAF | SSIM | Y/Cb/Cr PSNR | Seconds | Peak FFmpeg KiB |
|---|---:|---:|---:|---|---:|---:|
| x265-Q26-standard | 5,169,545 | 91.931942 | 0.994307 | 40.7944/38.8009/38.0201 | 55.110 | 390,652 |
| x265-Q28-standard | 3,737,083 | 90.176727 | 0.992808 | 39.8886/37.8042/37.0170 | 50.069 | 374,524 |
| AV1-P5-Q35-T1-QPC3-off | 4,711,957 | 94.420675 | 0.995479 | 42.1669/39.7925/39.1665 | 63.769 | 337,796 |
| AV1-P5-Q38.5-T1-QPC3-off | 2,831,553 | 93.115611 | 0.994782 | 41.2721/38.9283/37.5196 | 58.721 | 338,148 |
| AOM-CPU6-Q30-standard-governed | 2,295,473 | 91.622888 | 0.995088 | 40.7520/38.9358/37.3962 | 362.987 | 312,012 |

## Relative to x265-Q26-standard

| Candidate | Bytes Δ | Mean VMAF Δ | Worst 1s VMAF Δ | Weak | Negative 1s V/S/Y/Cb/Cr | Gate |
|---|---:|---:|---:|---:|---|---|
| AV1-P5-Q35-T1-QPC3-off | -8.852% | +2.48873 | +1.90744 | 5 | 0/0/0/0/0 | REJECT |
| AV1-P5-Q38.5-T1-QPC3-off | -45.226% | +1.18367 | +0.34461 | 32 | 0/1/0/4/24 | REJECT |
| AOM-CPU6-Q30-standard-governed | -55.596% | -0.30905 | -1.70934 | 122 | 18/0/14/5/19 | REJECT |

## Relative to x265-Q28-standard

| Candidate | Bytes Δ | Mean VMAF Δ | Worst 1s VMAF Δ | Weak | Negative 1s V/S/Y/Cb/Cr | Gate |
|---|---:|---:|---:|---:|---|---|
| AV1-P5-Q35-T1-QPC3-off | +26.086% | +4.24395 | +3.43728 | 1 | 0/0/0/0/0 | REJECT |
| AV1-P5-Q38.5-T1-QPC3-off | -24.231% | +2.93888 | +1.94042 | 5 | 0/0/0/0/0 | REJECT |
| AOM-CPU6-Q30-standard-governed | -38.576% | +1.44616 | -0.01785 | 38 | 1/0/0/0/7 | REJECT |

AOM CPU6 tested with exact current 1 GiB cgroup governor on a controlled snapshot: lag=8, row-mt=0, filter threads=1, output threads=2, SSIM tune. This is command parity only, not a live headroom test. None of these local passes implies general source fidelity, safe Railway headroom, or live activation. [Raw rows and actual governed command evidence](av1-quality-first-detail-independent-governed.jsonl).

**Interpretation:** P5 Q35 off and P5 Q38.5 off are both rejected for five weak (>2 VMAF loss) frames on their respective Q26/Q28 references despite positive mean and all nonnegative 1-second metrics. Governed libaom Q30 standard uses the actual current conservative 1 GiB/2-vCPU command on a controlled snapshot (row-mt=0, filter threads=1, lag=8). It saves 38.576% bytes vs Q28 but has 38 weak frames and eight negative metric windows (VMAF 1, Cr 7), and saves 55.596% vs Q26 but has 122 weak frames and 56 negative windows. Its 362.987s wall time and 312012 KiB process peak are local measured values, not live Railway resource/admission proof. No candidate passes the full guard on this distinct source, so neither one-size-fits-all recipe nor codec switch is justified. Further finer P5/P4 tests target weak tails and preserve size.
