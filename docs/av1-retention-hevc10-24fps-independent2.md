# Independent true 10-bit gradient holdout and slower-preset test

![Distinct decoded gradient sources A and B with measured results on B](assets/av1-retention-hevc10-24fps-independent2.svg)

A follow-up to [the seven-recipe native dark gradient frontier](av1-retention-hevc10-24fps-frontier.md) tests an independently generated 10-bit 4:2:0 SDR gradient with a moving diagonal ribbon, rectangles and changing chroma. It is not source A's disk/mesh or an 8-bit up-conversion. At t=6s, decoded low-bit counts modulo four on B are [779998, 777998, 777900, 774504]. Exact decoded native 288-frame source B SHA-256: `ca11473d6f1eb583e24341339896dca7996fc9be53df2b56bebd224853a09bfd`; different from A `5a6a0b270432fb82a8802649bc4c7a65761b5ef8414410da38e315ddaa7525a8`. All B trials independently use the same decoded source and verified 4–8 second 96-frame native FFV1 stage, identical decoded timebase/PTS and display color proof.

The reference is the observed fixed x265 Q26/LA14/GOP96/filter2 720p recipe, 38,587 B video-only. The SVT-AV1 candidates are 900p, with governed LP1/lookahead8, H4 and `tf-strength=0`. All profiles in this report are offline experimental refinements, not supported new command profiles. P3 is measured as a slower quality-focused alternative to the P4 recipe; neither production defaults nor admission floors are changed.

| Candidate | Video bytes | Savings | Mean VMAF v0/v1 | Weak frames v0/v1 | Negative local cells | FR CAMBI | Verdict |
|---|---:|---:|---:|---:|---:|---|---|
| P4 Q34.5 H4 TF0 | 26,894 | 30.303% | +3.882 / +4.399 | 0/2 | 0 | rejected | REJECT |
| P4 Q32 H4 TF0 | 31,295 | 18.898% | +4.855 / +3.481 | 0/2 | 0 | rejected | REJECT |
| P3 Q34.5 H4 TF0 | 27,180 | 29.562% | +3.790 / +3.400 | 0/4 | 0 | rejected | REJECT |
| P3 Q32 H4 TF0 | 32,175 | 16.617% | +4.958 / +4.036 | 0/2 | 0 | passed | REJECT |

- P4 Q34.5 H4 TF0: worst one-second CAMBI +0.00255854; candidate time 14.329s; peak candidate / metric child 406,220/359,956 KiB.
- P4 Q32 H4 TF0: worst one-second CAMBI +0.00008075; candidate time 12.501s; peak candidate / metric child 406,020/371,740 KiB.
- P3 Q34.5 H4 TF0: worst one-second CAMBI +0.00158117; candidate time 28.329s; peak candidate / metric child 409,556/379,164 KiB.
- P3 Q32 H4 TF0: worst one-second CAMBI -0.00022425; candidate time 25.037s; peak candidate / metric child 411,848/372,172 KiB.

The Q34.5 P4 sample on B loses only two individual secondary VMAF frames (delta −2.267918 and −2.024986), and the Q32 P4 trial still has two weak frames; the latter's worst positive FR CAMBI window is only +0.00008075, but positive is still a rejection. Both have zero negative local metric cells and positive mean VMAF. At equivalent recipe Q32/H4/TF0, P3 removed the last CAMBI increase but still had two secondary weak frames and used 880 more bytes than P4. At Q34.5, P3 was slower, had four secondary weak frames instead of two, and still failed CAMBI. Slower coding is therefore not a universal quality fix for this source. These exact near-boundary failures demonstrate why strict gates are not rounded away.

No tested recipe passed every gate on independent source B. Source A was also rejected. Keep the x265 fallback; do not loosen gates or use the better average VMAF as a substitute for local evidence.

These are synthetic video-only local measurements, not production, HDR, natural footage or Railway aggregate RAM evidence. [Raw measured proof](av1-retention-hevc10-24fps-independent2-proof.json).
