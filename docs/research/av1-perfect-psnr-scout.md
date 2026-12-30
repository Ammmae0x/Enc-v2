# Handle perfectly reconstructed PSNR planes in AV1 preview

![Measured zero-error fixture and corrected report-only decision](../images/av1-perfect-psnr-scout.svg)

## Reproduced defect

Using pinned FFmpeg 8.1/SVT-AV1 4.3, generated a neutral gray 320×180 24fps 4-second FFV1 source. Encoded x265 CRF26 and SVT P9 CRF36, and ran the same shared reference filter graph as the preview. Both produced exactly 96 FFmpeg PSNR stats rows; the logs were byte-identical.

```
n:1 mse_avg:0.00 mse_y:0.00 mse_u:0.00 mse_v:0.00 psnr_avg:inf psnr_y:inf psnr_u:inf psnr_v:inf
```

The previous parser rejected the legitimate perfect planes as `Unqualified PSNR scout metric`. In the corrected paired parser, an explicit positive infinity must have a matching zero MSE for that plane; two perfect planes tie (0 dB difference). An asymmetric infinity has no finite dB delta and stays inconclusive. No NaN, overflow, missing/duplicate/nonzero MSE or non-finite computed scores are admitted. Existing finite window loss threshold is unchanged.

A separate full libvmaf check produced identical 96 frame rows: mean VMAF 97.428043, SSIM 1.0, PSNR Y/Cb/Cr 72 dB each. These are the library's finite reported metrics, not substituted for the FFmpeg infinite value in the quick scout. The corrected quick scout only returns `full_evidence_required` with zero paired delta; it does not imply a full-video pass or enable AV1.

## Reproduction outline

```sh
ffmpeg -f lavfi -i 'color=gray:s=320x180:r=24:d=4' -vf format=yuv420p10le -c:v ffv1 source.mkv
ffmpeg -i source.mkv -c:v libx265 -preset fast -crf 26 \
  -x265-params 'pools=1:frame-threads=1:rc-lookahead=14' -threads 1 -an ref.mkv
ffmpeg -i source.mkv -c:v libsvtav1 -preset 9 \
  -svtav1-params 'crf=36:lp=1:lookahead=8:tune=4' -threads 1 -an cand.mkv
```

Use `shared_psnr_scout_argv` with these local files, and `full_vmaf_argv` for each independent full metric check. No live source or production setting was changed. This is a correctness fix for sampled evidence, not a throughput or fidelity claim on other footage.
