# AV1 quality-first full preview report mode

![Actual controlled decision test outcomes](av1-quality-first-preview-policy.svg)

The default adaptive preview rejects a slower sample and can stop when conservative net projected speed savings become nonpositive, before evaluating the full local metrics. With quality and compression now the priority, explicit `/crftest adaptive --quality-first` (optional `--reference 28` within the existing measured scope) selects full report mode, but only treats time as a reported tradeoff. It does not modify the selected recipe or live settings and does not admit a codec. The old default and full speed-qualified modes remain unchanged.

The existing size, independently witnessed PTS/geometry, shared PSNR, per-frame full VMAF/SSIM/Y/Cb/Cr, source and temporary identities, memory headroom, semaphore and deadlines are mandatory. A quality/size sample pass uses a separate `quality_size_sample_evidence` result (not speed-qualified), only after all three windows pass. The negative conservative time projection is still reported. No new timeout or unsafe memory assumption.

## Controlled actual entrypoint verification

Media tools are stubbed with a 2s reference and 3s candidate, size and per-window outcomes controlled. These are real control-flow test outputs, **not encoded quality or production throughput measurements**. Parser verified old and explicit modes, alternate reference, `--` path, invalid/duplicate options. No Apply/persistence in command regression tests.

| Mode | Condition | Result | PSNR windows | Full metric windows | Clean |
|---|---|---|---:|---:|---|
| Default | Smaller + full fidelity, slower | `sample_speed` | 0 | 0 | yes |
| Quality-first | Smaller + full fidelity, slower | `quality_size_sample_only` | 3 | 3 | yes |
| Quality-first | Candidate larger | `sample_size` | 0 | 0 | yes |
| Quality-first | Local PSNR loss | `local_psnr` | 1 | 0 | yes |
| Quality-first | Full local fidelity loss | `local_full_quality` | 1 | 1 | yes |
| Quality-first | Full metric timeout | `full_quality_unavailable` | 1 | 1 | yes |
| Quality-first | Memory headroom denial | `memory_headroom` | 0 | 0 | yes |

[Seven controlled entrypoint outcomes](av1-quality-first-preview-policy.jsonl).
