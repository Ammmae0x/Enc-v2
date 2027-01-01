# Preserve source-access failures without replaying unchanged restricted URLs

**Observed production state (redacted):** 23 permanent snapshots, zero transient; three additional distinct source-access failures after a successful encode and gallery. The deployed older bot's Telegram /failed report still displayed legacy TRANSIENT_NET / Retryable tags even though the aggregate classified these snapshots as permanent. Current main already repaired the normal DOWNLOAD classification and quick-codec affordances. The residual gap was stale ERROR/TRANSIENT_NET rows and broad manual/batch/quarantine replay paths.

![Source-access failure preservation and replay eligibility](assets/source-access-replay-gate.svg)

A source login requirement, JavaScript challenge, region restriction, unsafe destination, or explicit source host access denial cannot be fixed by retrying CRF, remuxing, or replaying the same URL. This patch:

- Recognizes only the downloader's fixed canonical source-access summaries across legacy error labels. Generic 401/403 text alone is **not** enough: require an actual non-Telegram direct HTTP(S) DOWNLOAD snapshot with host provenance. An unrelated Telegram upload/download 403 is not classified as a source-site access block.
- Uses the same source-block decision for classification, quick-codec controls, bulk/manual and batch replay, and held-quarantine replay. Source-access failures remain stored and unchanged; eligibility-only retries do not queue them. Other eligible manual retries are unchanged.
- The Telegram view labels blocked rows and does not expose a Retry All control for an auth-only list. A valid public replacement or authorized local file can be added through existing intake; the failed snapshot is preserved. No login, external access workaround, queue/preset change, or deployment.

Regression coverage includes canonical messages under stale error labels, persisted round trips, an unrelated Telegram 403, URL text containing 403, manual and batch retry with only blocked items, mixed permitted/blocked snapshots, and held-quarantine replay. The existing transient cooldown replay remains unaffected.
