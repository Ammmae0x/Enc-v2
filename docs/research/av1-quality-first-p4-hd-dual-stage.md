# HD quality-first P4 dual lossless-stage research
![Actual measured quality outcomes and serial tool timing](av1-quality-first-p4-hd-dual-stage.svg)

Two independent neutral deterministic sources from #1078 and #1079, exact source packet signatures checked against full-source evidence. For each 4-second window, separate scale-only (AV1) and standard denoise (x265) 10-bit lossless H.264 intermediates are generated using the repository's actual bounded stage command, and both decoded witnesses must match all 120 source SHA-256 pixel hash rows and normalized timestamps. Each output has the same normalized 120 PTS as both stages. The reference and AV1 encode commands use the actual preview helper, with the AV1 command passed through the exact low-memory governor. Compare both outputs to the original scale-only stage using full per-frame VMAF, SSIM and Y/Cb/Cr PSNR. No output is trusted just because the stage uses QP0.

**6/6 strict quality-size comparisons passed.** The local run uses the original-scale target, not the two-target runtime gate; it is strictly research, not proof of deployability. Disk intermediates stored in disposable lab RAM-backed temp paths, not a cgroup usage claim or a recommended production storage layout.

| Source / offset | Size Δ | Mean VMAF Δ | Weak | Negative 1s blocks V/S/Y/Cb/Cr | Peak FFmpeg KiB x265/AV1 | Dual-stage and verify s | Encode s x265/AV1 | Metrics s | Total tools s | Gate |
|---|---:|---:|---:|---|---|---:|---|---:|---:|---|
| pan 3s | -5.610% | +2.834899 | 0 | 0/0/0/0/0 | 368,880/291,684 | 12.053 | 9.619/16.782 | 13.777 | 52.231 | PASS |
| pan 10s | -2.508% | +2.888787 | 0 | 0/0/0/0/0 | 368,608/291,968 | 12.865 | 10.025/15.905 | 13.231 | 52.026 | PASS |
| pan 17s | -5.032% | +2.908122 | 0 | 0/0/0/0/0 | 371,088/290,996 | 13.178 | 9.251/14.910 | 12.845 | 50.184 | PASS |
| grid 3s | -6.525% | +2.457664 | 0 | 0/0/0/0/0 | 364,500/287,848 | 11.343 | 6.996/12.663 | 12.737 | 43.739 | PASS |
| grid 10s | -2.406% | +2.187153 | 0 | 0/0/0/0/0 | 364,996/288,384 | 11.212 | 6.540/12.291 | 12.140 | 42.183 | PASS |
| grid 17s | -4.070% | +2.169314 | 0 | 0/0/0/0/0 | 365,048/288,372 | 10.578 | 6.946/12.248 | 12.707 | 42.479 | PASS |

**pan sequential measured subprocess time: 154.441s.** Exceeds the existing 120s overall preview budget even before additional runtime gates. Do not enable this recipe in that path.


**grid sequential measured subprocess time: 128.401s.** Exceeds the existing 120s overall preview budget even before additional runtime gates. Do not enable this recipe in that path.

[Full measured evidence, exact stage-hash digests and commands](av1-quality-first-p4-hd-dual-stage.json). No runtime or live preset changes; no gate relaxation.

## Decision

Quality-size results remain favorable: 6/6 sampled comparisons pass (2.41–6.53% smaller; +2.17–2.91 mean VMAF). Exact decoded pixel hashes and normalized timestamps verify every intermediate before use. AV1 process peak 287,848–291,968 KiB versus x265 364,500–371,088 KiB, but these do not include the bot, page cache, or both temporary files. Both sources exceeded the 120-second scout deadline (and this was only one of the two fidelity targets). This is not an admission-ready or activated profile. Investigate overhead without changing fidelity, actual output or production headroom, and continue with independent dark-gradient and low-motion fixtures.
