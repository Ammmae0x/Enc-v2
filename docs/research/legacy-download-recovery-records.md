# Reconcile stale persisted download recovery records

![Controlled persisted failure recovery tests](legacy-download-recovery-records.svg)

A former deployment can save a reason with an incorrect recovery category and transient flag. The current classifier must be applied to known sanitized download reasons when the failed record is loaded or serialized: otherwise the old label can survive an upgrade even after the classifier itself is fixed. Reconcile explicit known reasons only; preserve an existing non-retryable classification if a later reason merely suggests a transient condition. Do not promote unknown failures or change non-download classifications.

Controlled examples: a previously marked transient login/challenge/region denial becomes non-retryable; a stale “disk pressure” label for a host quota becomes CDN rate limit; a stored codec-config label for download timeout becomes transient network. An old Media host cooling down record becomes host cooldown retryable unless the stored category already blocks retry.

Five direct stale-label tests failed before the fix. After the fix **16/16 focused tests passed**, including round-trip serialization/deserialization and controls for genuine protected/unknown failures; changed-file CI Ruff selections passed. No automatic queue replay, deletion, or production deployment.
