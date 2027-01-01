# Download recovery: classify canonical media errors correctly

![Controlled canonical-summary regression cases](download-recovery-canonical-summaries.svg)

The downloader sanitizes raw extractor failures with `media_registry.classify_media_error` before wrapping the result in a RuntimeError. Recovery previously classified canonical login/challenge/region messages as transient on the failed-job record, canonical host rate-limit messages as disk quota errors, and a canonical download timeout containing “stalled” as codec configuration. As a result the failed-job playbook was inaccurate and rate-limit/timeout retries could use the wrong scope.

| Canonical category | Prior recovery | Correct recovery / retry scope |
|---|---|---|
| Cookie/login/password required | transient network on DOWNLOAD record | auth or policy / none |
| JavaScript/anti-bot challenge | transient network on DOWNLOAD record | auth or policy / none |
| Geo-blocked | transient network on DOWNLOAD record | auth or policy / none |
| Host rate-limited or quota exceeded | disk pressure | CDN rate limit / host |
| Download timed out or connection stalled | codec config | transient network / host |

Explicit disk pressure, true disk/filesystem/storage quota errors, missing and forbidden sources, and URL stripping remain intact. No challenge bypass, credential handling change, queue mutation or retry-policy expansion for protected media. The fix makes the existing recovery action and bounded host retry scope agree with known sanitized failures.

Tests use the real `classify_media_error` and `recovery_category` functions: **7 failed / 8 passed before, 15/15 passed after**. Changed-file CI Ruff selections pass. The previously merged host-circuit scheduler work is unchanged.
