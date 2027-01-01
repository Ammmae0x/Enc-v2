# Report the measured quality warning for the delivered artifact

During a healthy production delivery, a completed encode measured **SSIM 0.923854** (warning log rounded to 0.9239) and approximately **81.07% size savings**. The live configuration had Auto Quality Check enabled with threshold **0.93**, but Auto Quality Retry and the separate Quality Guard were both disabled. Upload and screenshot gallery succeeded. The completion note did not show the low-SSIM threshold warning.

![Measured comparison warning and delivery evidence](assets/delivery-quality-warning.svg)

The diagram is a redacted explanatory reconstruction of observed numeric measurements and configuration, not a screenshot of private media. This is a sampled comparison, not proof of a whole-video visual defect or an AV1-vs-x265 quality result. The actual encoder was x265 fallback.

## Changes

- Finalize the warning **after** optional retries, against the stricter of the enabled quality-check and minimum-SSIM thresholds. A successful retry above the threshold clears the warning; disabled retry no longer suppresses a measured warning. No extra measurement or encode is started.
- Telegram caption and inline/overlap completion details identify the actual threshold without claiming a rounded equality is a loss. History shows the warning and validated numeric threshold. Old records with no threshold retain a generic warning.
- If a larger-output policy or autorule substitutes the original or an alternative remux, clear discarded-candidate scores/retry labels; persist the replacement decision snapshot so a crash/restart cannot resurrect the stale comparison. Existing subtitle preservation and output validation are untouched.

No production setting changes, retries, quality admission changes, or deployment. The user can use the existing quality-policy controls to decide whether additional work per low-SSIM job is desirable; this change only makes the outcome accurate.
