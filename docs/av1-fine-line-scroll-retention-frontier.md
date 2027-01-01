# AV1 original-display retention — fine-line scrolling holdout

![Measured compression and quality frontier](assets/av1-fine-line-scroll-retention-frontier.svg)

This is an independent, deliberately high-frequency synthetic test, not private footage. Two 12-second silent CFR30 H.264 streams were composed from color backgrounds, one-pixel grids, and a moving card. Input is 1920×1080, explicitly BT.709 limited range, square pixels. The decoded-frame witness is 360 frames, SHA-256 `25a2dc4addd593804d31d6e33a9891ea207f7ace015ff7440d9ba4131a71b8a1`; the chart's six-second still was separately regenerated after verifying the complete witness.

All runs used the existing pinned retention scout (report-only; 4–8 s window) with the same exact staged source and reference x265 720p Q28, lookahead 12, versus AV1 900p P4. No gate was relaxed.

| SVT CRF | x265 bytes | AV1 bytes | Size delta | Mean VMAF v0 / v1 delta | Gate |
|---|---:|---:|---:|---:|---|
| 40 | 149,814 | 173,773 | +15.99% | +13.039 / +16.210 | Rejected — size |
| 42 | 149,814 | 147,139 | −1.79% | +13.312 / +15.638 | Passed sample |
| 43.75 | 149,814 | 128,829 | −14.01% | +12.542 / +14.627 | Passed sample |

All three had zero weak frames in both VMAF versions, zero negative local one-second windows in all six metrics, no FR CAMBI regression, and exact source/candidate timing. All three were slower than reference in this local two-core experiment. Peak individual tool RSS across each trial: 510,772, 525,292, and 518,332 KiB, respectively. This is per-child local RSS, not aggregate container/Railway memory. Existing admission thresholds/timeouts remain unchanged.

**Conclusion:** The lower Q40 candidate validated on two earlier flat-art sources is not universal; here it violates the size requirement despite strong measured quality. The existing Q43.75 report candidate passes this one strict sample with stronger compression. Do not globally activate either preset or infer quality for other footage. Require independent holdouts and continuous-source validation before changing the active encoder.

[Raw machine-readable measured results](av1-fine-line-scroll-retention-frontier.json).

### Fixture recipe

```text
color=c=0xDADDE2:s=1920x1080:r=30:d=12
color=c=0xECF1F3:s=526x298:r=30:d=12
[0:v]drawbox=x=0:y=0:w=500:h=1080:color=0x202838:t=fill,drawgrid=width=85:height=51:thickness=1:color=0x556D80@0.8,drawbox=x=620:y=80:w=1100:h=930:color=0x132B42:t=2[bg];
[1:v]drawbox=x=0:y=0:w=526:h=298:color=0x19344D:t=2,drawgrid=width=17:height=11:thickness=1:color=0x4A6680,drawbox=x=22:y=18:w=482:h=262:color=0xCF606A:t=2,drawbox=x=92:y=87:w=342:h=124:color=0x192E42:t=fill,drawgrid=width=13:height=23:thickness=1:color=0xEAE0CC@0.9[card];
[bg][card]overlay=x='900-87*t':y='125+57*t':shortest=1,scale=out_color_matrix=bt709,format=yuv420p,setsar=1[v]
-map [v] -filter_complex_threads 2 -an -c:v libx264 -preset veryfast -crf 17 -threads 2 -g 120 -keyint_min 120 -sc_threshold 0 -pix_fmt yuv420p -color_primaries bt709 -color_trc bt709 -colorspace bt709 -color_range tv
```

FFmpeg 8.1.3 / SVT-AV1 4.3 in the local lab. Results are not a production memory eligibility certification.
