# Mixed-motion holdout: chroma and sample coverage

![Measured sample-versus-full-video counterexample and packet variation](../images/av1-mixed-chroma-holdout.svg)

Source: independent neutral 60s native 1280×720 HEVC10 24 FPS mixed-motion
fixture SHA-256 `5c2244b54e2c4c4b529f38dd7aea213d595d352f76b316bb67fa58dd538e72fa`.
Pinned FFmpeg 8.1/SVT 4.3, two CPU affinity, x265 effective CRF26 LA14
and same height-limited denoise filter. No user media.

## Targeted 4-second candidate screening

The original P9 Q36 tune4 lost chroma fidelity despite smaller, faster
samples. The following screens show worst one-second paired Cr delta
and VMAF weak-frame count for two sample windows. They are not a
full-video guarantee.

| Recipe | 9s size delta | 9s Cr delta dB | 9s weak frames | 30s size delta | 30s Cr delta dB | 30s weak frames |
|---|---:|---:|---:|---:|---:|---:|
| P9 Q36 T4 | −4.53% | −0.350 | 1 | −0.03% | −0.151 | 0 |
| P9 Q33.75 T4 QPC3 | −4.93% | −0.410 | 0 | −2.92% | −0.322 | 0 |
| P9 Q34.25 T4 QPC2 | −3.74% | −0.383 | 0 | −0.23% | −0.228 | 0 |
| P9 Q35 T2 | −13.75% | −0.564 | 21 | −11.31% | −0.646 | 14 |
| P8 Q35 T4 QPC2 | −9.96% | −0.323 | 0 | −4.67% | −0.172 | 0 |

On the 9s window, P9 Q34 tune0 raised Cr by +0.425 dB but was 7.50%
larger and lowered worst-second SSIM by 0.000276. Applying chroma qindex
offsets −8 produced identical sample bytes and metrics; trace_headers
showed zero emitted U DC/AC deltas. Explicit tune0 QM15 did change the
emitted qm_u to15, but remained 2.35% larger with SSIM loss. Requested
encoder flags are not proof of emitted bitstream behavior.

P8 Q34 tune4 QPC2 was the most promising 9s screen: 6.338 → 3.515s,
853804 → 825290 bytes, zero weak frames, worst-second VMAF +1.289680,
SSIM +0.000359375, Y +0.686253, Cb +0.389448, Cr +0.127826 dB.

## Full independent-quality gate on entire mixed source

| Recipe | Seconds | Peak process RSS KiB | Bytes | VMAF mean | SSIM mean | Y / Cb / Cr PSNR mean |
|---|---:|---:|---:|---:|---:|---|
| x265 CRF26 LA14 | 46.043 | 394100 | 12396681 | 94.071756 | .998794 | 43.946965 / 43.129795 / 42.788844 |
| P8 Q34 T4 QPC2 | 51.828 | 290344 | 12342094 | 95.496040 | .999218 | 45.110882 / 43.885483 / 43.253331 |

The full AV1 output matches all 1,440 decoded timestamps, uses 26.3%
less peak process RSS and 0.44% fewer bytes, and improves **all five
pooled metrics**. It nevertheless takes 12.56% longer; seven frames
lose more than two VMAF points and nine of sixty Cr windows fall below
reference (worst −0.332303 dB). **Reject the production recipe.**

## Source sampling coverage

Original preview positions on this 60s source (9, 30, 51) missed
the high-packet portion. Twelve bounded packet seeks took approximately
0.19s; native 4-second windows at 14s and 18s contain 2,651,702 and
2,467,672 bytes versus 1,866,002 maximum at the original positions.
This is an ordering/coverage clue, not a codec admission decision.

The additional 18s screen already rejects P8 Q34 QPC2: 1,048,246 →
1,103,370 bytes (+5.26%), Cr −0.390233 dB, despite 35.1% faster short
encode. The 22s screen rejects too: +14.41% bytes, six weak frames,
despite 40.45% short-encode speedup. This demonstrates that adding an
appropriately targeted hard window can reject a misleading easy sample
earlier. Further validate a sparse packet-extreme strategy independently;
no sampling algorithm or production defaults are changed in this report.

The highest-packet 14s window also rejects the same candidate: 1,154,633
→1,157,868 bytes (+0.28%), and Cr −0.536600 dB, although the short
encode was 36.5% faster. This confirms why the high-packet window is a
useful *rejection witness* on this particular holdout.
