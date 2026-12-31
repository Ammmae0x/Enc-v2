# Combined dual VMAF quality-first witness

![Measured equivalence and actual replay](av1-quality-first-combined-dual-vmaf-witness.svg)

A second, independently pinned VMAF model (v1.0.16_3d0h) strengthens the existing v0.6.1 witness for the explicitly scoped native H.264 BT.709 720p30 Q26/Q28 quality-first preview. Request both model scores in a single libvmaf filter with distinct names; V0, PSNR, SSIM, and original full-reference CAMBI remain strict, as do all source identities/timestamps and size gates. A missing or malformed V1 score makes the result inconclusive; either model can reject. No codec admission or default preset change.

Controlled 120-frame sample: every V0/V1 and shared metric exactly matches independent evaluations (max absolute delta zero). The two sequential evaluations took 15.153s vs combined 9.533s. Peak child RSS rises from 244.1 to 309.6 MiB. Scope the dual metric admission floor to 576 MiB, retaining bounded subprocess timeout and watchdog; rescope total preview deadlines only for the two H.264 opt-in proposals.

| Reference | Prior V0-only total | Actual dual total | Deadline | V0-only metric peak MiB | Dual metric peak MiB | Exact windows |
|---|---:|---:|---:|---:|---:|---|
| Q28 | 263.062s | 272.094s | 330s | 245.9 | 304.6 | 3/3 |
| Q26 | 387.327s | 413.197s | 480s | 239.8 | 311.1 | 3/3 |

**Real rejection witness:** exact previous pan challenge at offset24, x265 Q26 vs AV1 P3/Q34.75/H2/TF0, 1,330,853 vs 1,343,887 bytes. All original V0 and local metric windows pass, but combined original V1 rejects frame #45 (-2.087729 VMAF). Exact source/stage, encoded packet signatures and decoded timing match the earlier independent benchmark.

All 7s/24s/40s windows replay the exact previously measured controlled H.264 source, reference/candidate byte counts and independently measured original/filtered dual metrics. 720 aligned source frames across two reference runs, zero weak or negative local windows, zero FR CAMBI increase. Actual control flow executes real FFmpeg tools using simulated local semaphore, memory and watchdog adapters. This is a sampled laboratory result, not proof of full-video quality or Railway memory usage.

[Raw evidence](av1-quality-first-combined-dual-vmaf-witness.json).
