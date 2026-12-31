# Native 720p60 AV1 P2/Q32.5 cross-source qualification

![Cross-source measured evidence](av1-native720-gradient60-q26-q32-5-cross-source.svg)

![Actual decoded representative frame crops](av1-native720-gradient60-q26-q32-5-cross-source-crops.jpg)

The first 48s source uses spiral gradients, grid and noise; the independent 48s source uses a different linear gradient seed, palette, movement, grid density and noise seed. Both are neutral synthetic native 720p60 8-bit H.264 BT.709, exact staged decoded hashes and PTS, and matched display metadata. Reference x265 fast CRF26 LA14 filter threads 2 pools2. Candidate SVT-AV1 P2 Q32.5 Tune1 QPC3 H2 TF0 LP1 LA8, no film grain.

| Source | Offset | Size change | Original VMAF V0/V1 Δ | Weak / negative observations | Worst Cb Δ | Time / peak | Gate |
|---|---:|---:|---|---:|---:|---|---|
| A · spiral/grid/noise | 7s | -3.906749% | +1.890297/+2.561607 | 0/0 | +0.248537 | 76.434s / 225,424 KiB | Pass |
| A · spiral/grid/noise | 24s | -11.114702% | +3.663435/+2.556740 | 0/0 | +1.070874 | 95.890s / 232,116 KiB | Pass |
| A · spiral/grid/noise | 40s | -6.277244% | +2.431720/+2.638544 | 0/0 | +0.092618 | 82.958s / 226,896 KiB | Pass |
| B · linear/grid/noise | 7s | -10.447324% | +2.697069/+1.400004 | 1/6 | -0.167326 | 78.432s / 226,508 KiB | Reject |
| B · linear/grid/noise | 24s | -10.504026% | +2.831850/+2.119877 | 0/0 | +1.532706 | 84.730s / 228,740 KiB | Pass |
| B · linear/grid/noise | 40s | +3.127173% | +1.592773/+1.761745 | 2/0 | +0.046274 | 74.362s / 226,480 KiB | Reject |

Source A passes 3/3 windows with 7.741597% fewer aggregate bytes. Source B passes only 1/3 windows despite 6.568550% aggregate reduction: early 7s has one original-secondary-model weak frame, negative Cb/Cr blocks and positive full-reference CAMBI delta; late 40s is 3.127173% larger and has one weak frame in the secondary model in both fidelity domains. Therefore the recipe is not globally qualified. A positive aggregate cannot hide any failing window.

Each sample is independently checked on both VMAF models, filtered and original-reference details, one-second SSIM and Y/Cb/Cr PSNR, zero VMAF loss >2 per frame, full-reference CAMBI and no larger output. Timing is local encoder only; production end-to-end and memory safety have not been qualified. No quality gate is relaxed.
[Exact sanitized evidence](av1-native720-gradient60-q26-q32-5-cross-source.json).
