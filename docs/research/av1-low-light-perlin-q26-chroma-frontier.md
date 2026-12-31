# Low-light native H.264 AV1: preserve chroma while compressing

![Strict local quality frontier](av1-low-light-perlin-q26-chroma-frontier.svg)

![Actual aligned decoded crops](av1-low-light-perlin-q26-chroma-frontier-crops.svg)

Controlled synthetic low-light Perlin texture, 16s 720p30 progressive H.264 8-bit BT.709; exact offset 7s, 120 aligned frames. Compare to the observed x265 Q26/LA14 configuration. The x265 packet signature, exact staged decoded hash and source identity match every run. Two VMAF models are evaluated on original and filtered domains together with SSIM, Y/Cb/Cr PSNR and full-reference CAMBI.

| Candidate | Size Δ | Original VMAF V0/V1 Δ | Weak frames V0/V1 | Negative Cb windows | Worst Cb Δ (dB) | Gate |
|---|---:|---|---|---:|---:|---|
| P2-Q35-T1-QPC3-TF0-H2 | -61.949% | +0.253/+1.225 | 1/0 | 1 | -0.054326 | Reject |
| P3-Q35-T1-QPC3-TF0-H2 | -65.782% | -0.243/+0.329 | 4/3 | 0 | +0.000000 | Reject |
| P2-Q30-T1-QPC3-TF0-H2 | -43.323% | +1.111/+2.586 | 0/0 | 3 | -0.028753 | Reject |
| P2-Q27-T1-QPC3-TF0-H2 | -27.717% | +1.423/+3.095 | 0/0 | 3 | -0.013409 | Reject |
| P2-Q30-T1-QPC3-TF0-H2-UV-4 | -43.323% | +1.111/+2.586 | 0/0 | 3 | -0.028753 | Reject |
| P2-Q30-T1-QPC3-TF0-H2-UV-8 | -43.323% | +1.111/+2.586 | 0/0 | 3 | -0.028753 | Reject |
| P2-Q24-T1-QPC3-TF0-H2 | -2.483% | +1.804/+3.757 | 0/0 | 3 | -0.016503 | Reject |
| P2-Q20-T1-QPC3-TF0-H2 | +36.318% | +2.213/+4.309 | 0/0 | 2 | -0.000610 | Reject |

The unmodified Q30 candidate preserves VMAF tails but violates original Cb local quality in three windows. The Cb-only DC and AC offset of -4 produced an invalid AV1 stream on the installed SVT/FFmpeg combination (decoded timeline assertion failed; 118 invalid repeated frame-header and 119 OBU parse messages). No size or quality is claimed for that output. Symmetric U/V offsets -4 and -8 yielded the same 120 packet payload digest and container bytes as Q30 without offsets. They deliver no measured improvement. This is source- and build-specific evidence, not a claim that all chroma offsets behave this way. Existing output verification remains mandatory and the live preset stays unchanged.

[Raw measured evidence](av1-low-light-perlin-q26-chroma-frontier.json).
