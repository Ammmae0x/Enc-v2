# True 10-bit dark-gradient and motion holdout (HEVC10 / 24fps)

![Actual dark-gradient source, decoded low-bit populations and measured AV1 quality gates](assets/av1-retention-hevc10-24fps-gradient.svg)

This independent synthetic fixture directly constructs 1080p24 10-bit YUV samples: a low-luminance smooth gradient, changing chroma, moving disk and fine mesh. It is not merely eight-bit art expanded to a ten-bit container and is not HDR or natural video. The native HEVC input (Q17, GOP96) has 288 decoded frames; modulo-4 counts at 6s are [780261, 779990, 772373, 777776], proving decoded lower two bits are populated. Both runs independently regenerate the same decoded full-source witness `5a6a0b270432fb82a8802649bc4c7a65761b5ef8414410da38e315ddaa7525a8` and use the actual report-only 4–8s 96-frame runner with native FFV1 10-bit stage and exact decoded PTS/pixel proof.

## Paired comparison

Reference: x265 Q26/LA14/pools2/filter2/GOP96 720p as observed on Railway, 40,011 video-only bytes. Each SVT-AV1 candidate is P4 900p, one metric worker, original-display comparison, same strict gates. No active production preset changes.

| Candidate CRF | Bytes | Savings | Mean VMAF v0/v1 | Weak frames v0/v1 | Negative local cells | FR CAMBI | Verdict |
|---|---:|---:|---:|---:|---:|---|---|
| Q43.75 | 16,429 | 58.939% | +0.017 / +1.631 | 12/9 | 3 | rejected | REJECT |
| Q40 | 20,719 | 48.217% | +1.756 / +3.251 | 4/7 | 1 | rejected | REJECT |

- Q43.75: worst VMAF v0/v1 1s -2.262858/-0.112479, worst FR CAMBI +0.029091; candidate encode 16.464s, peak child 404,984 KiB; metric peak 362,604 KiB.
- Q40: worst VMAF v0/v1 1s -0.357347/+2.399231, worst FR CAMBI +0.002748; candidate encode 14.626s, peak child 404,276 KiB; metric peak 361,560 KiB.

The Q43.75 result is deliberately not globally qualified: despite positive average VMAF and substantially smaller bytes, 12 and 9 weak frames, three negative local metric cells and a positive CAMBI window fail the mandatory gates. Q40 reduces negative local cells from three to one and the worst positive CAMBI delta by roughly 90.6%, but still has 4/7 weak frames and one positive banding window, so it must also be rejected. Mean improvement and savings alone do not establish exact local quality. All reports are valid only for their measured sample; no inference to a full file or different source.

## Report consistency fix

A report's summary could formerly say PASS even if its represented weak frames, local metrics, banding or size contradicted that status. The formatter now validates:
- Both VMAF models, exact bounded counts, all six metric keys and complete finite mean/worst deltas; count/negative-window index correspondence and non-contradictory summary signs (including legitimate signed-zero rounding).
- Full-reference banding status and bounded positive-window indices; the reported fidelity/quality/size status and final verdict must match the represented gate evidence.
- A valid rejection labels the actual failed gates with a compact fixed vocabulary. No underlying measurement threshold, deadline, memory admission, source family, active codec or queue behavior is changed.

Local scoped harness ran actual test functions: **182 passed** on the patched source, vs **153 passed / 29 failed** with these tests against the previous formatter. Full pytest/dispatch is reserved for hosted CI. Actual previously passing HEVC10 and actual rejected native-gradient reports were replayed successfully through the patched formatter; old 25fps proof was replayed with its explicit source-profile identity supplied.

[Raw paired measured proof including checked report text](av1-retention-hevc10-24fps-gradient-proof.json).

For the separate flat-art source's continuous result, see [the 12-second continuous HEVC10 holdout](av1-retention-hevc10-24fps-continuous.md). Local child RSS is not aggregate Railway consumption; do not use these results for global AV1 activation.
