# Preprocessing-only detail preservation

![Actual decoded source and filtered crops](av1-quality-first-preprocessing-crops.svg)

**Neutral diagnostic, not an encode or production result.** Synthetic 1080p30 grid/text/motion 24s source, exact decoded frame 360, all cropped regions identical before display enlargement. Difference panels show absolute RGB difference from the scale-only crop multiplied by four for visibility (black means identical); they are not original colors. Target is original decoded input scaled to 1280×720 with Lanczos, with no second lossless/lossy encoder. Each filter is evaluated against that target on all 720 frames. Source hash `de5ce1af7b110ef2ff8ed3231850b5633f65604596746563a49c63905de4c26c`.

| Filter | Mean VMAF | Worst 1s VMAF | Mean float SSIM | PSNR Y/Cb/Cr (dB) |
|---|---:|---:|---:|---|
| preprocess-standard | 99.58391 | 99.02653 | 0.999619 | 56.839/56.175/56.209 |
| preprocess-mild | 99.74010 | 99.25870 | 0.999854 | 61.450/61.061/61.028 |

Metrics describe preprocessing loss compared with the scale-only target, not whether denoising is perceptually undesirable in every source. Compression/encoder comparisons are separate. No production adjustments. [Raw measured rows](av1-quality-first-preprocessing-only.jsonl).

Display sheet includes lossless PNG crops of actual decoded source frames; the 2× display and ×4 difference are for illustration. Metric computation uses all original decoded video frames.
