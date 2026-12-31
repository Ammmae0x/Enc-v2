# Q28 x265-reference sensitivity and independent grain holdout

![Measured reference controls and independent holdout](av1-quality-first-grain-q28-control-holdout.svg)

The neutral noisy replay in [the earlier Q28 comparison](av1-quality-first-grain-x265q28-alternate.md) used GOP96/filter threads2. A read-only Railway START at 10:23:14 UTC on Dec 31 showed Q28/LA12/FT1/pools2 with GOP120/filter threads1. The deployed revision's [GOP logic](https://github.com/Ammmae0x/Enc-v2/blob/4792adbb1f9886e7f0de5ccaeba0a9b18d5b09cc/bot/utils/video_intel.py#L593-L605) computes the default GOP as rounded FPS × 4 (clamped 24–300) when enabled and not explicitly set. GOP96 at native 24 fps is appropriate; the actual live job FPS is not independently verified. GOP120 on the same synthetic 24fps fixture is a sensitivity test (5 seconds). Later live Q26/LA14 starts remain separate references.

Freeze the exact noisy synthetic source and AV1 P5 Q37.25 Tune1 grain8/denoise1 TFstrength0 candidate; compare Q28 x265 G96/F2, G96/F1 and G120/F1 with all other reference parameters fixed. G96 F1/F2 have identical video-packet signatures, mux bytes, packet bytes and both quality model means. G120 has keyframes at 0 and 5 s instead of 0 and 4 s, and 785 fewer mux bytes. Thus the original result still passes the sensitivity check, not an exact live-media replay. On a distinct artificial-noise gradient source use cadence-correct G96/F1. Grain synthesis is verified by different decoded hashes with filmgrain on/off. All 192 normalized decoded PTS match in each fixture. No private media or production setting changes.

| Fixture / reference | x265 bytes | AV1 bytes | Δ bytes | VMAF Δ V0/V1 | Weak V0/V1 | Negative 1s V/S/Y/Cb/Cr (V0; V1) | Decision |
|---|---:|---:|---:|---|---|---|---|
| G96-F2 | 545,776 | 532,819 | -2.374% | +1.990/+2.696 | 0/0 | 0/0/0/0/0; 0/0/0/0/0 | Sample pass |
| G96-F1 | 545,776 | 532,819 | -2.374% | +1.990/+2.696 | 0/0 | 0/0/0/0/0; 0/0/0/0/0 | Sample pass |
| G120-F1 | 544,991 | 532,819 | -2.233% | +2.112/+2.723 | 0/0 | 0/0/0/0/0; 0/0/0/0/0 | Sample pass |
| Independent gradient G96-F1 | 55,530 | 47,367 | -14.700% | +2.462/+4.697 | 3/1 | 1/1/1/0/3; 0/1/1/0/3 | Reject |

The independent gradient is **rejected** despite its smaller file and improved mean VMAF: local losses are material under the strict quality-first gate. No universal activation, full-length or natural-grain claim. Timings are local reruns and not used for admission. [Exact raw evidence](av1-quality-first-grain-q28-control-holdout.json).
