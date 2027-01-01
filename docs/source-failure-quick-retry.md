# Block codec-only quick-retry actions for unavailable sources

![Observed failure notice (redacted reconstruction) and corrected recovery path](assets/source-failure-quick-retry.svg)

On 2027-01-01 at 09:53–09:54 UTC the bot recorded new download failures as `auth_or_policy`; the owner command later showed **20 recorded, 0 transient, 20 permanent**. The actual notices correctly explained that source authorization or intake policy must be checked before replaying, yet still rendered **Retry +2 CRF**, **Retry Remux** and **Retry hevc720_railway**. Those actions change encoding parameters, not access to an unavailable source.

The change uses the same existing recovery classification, including re-evaluating stale persisted download categories against known source errors:

- `auth_or_policy` and `permanent_source_gone`: retain the failure record and owner explanation, but do not allocate a quick-codec retry token or attach the three misleading buttons. If an old/in-flight token reaches the callback, reject it before touching queue metadata, removing the record, or persisting anything.
- Other eligible codec/recovery categories retain the existing quick actions. Existing ownership, lock ordering, stale-token binding, queue durability and held-job restrictions are unchanged.
- The explicit manual `/failed` recovery workflow remains available after the user legitimately fixes or replaces the source. No authentication bypass, changes to site access policy, automatic requeue, or deletion of failure snapshots.

Six focused local isolated actual function cases verify stale categories, every obsolete quick callback action, preserved source records, owner notice without markup, and unaffected ordinary codec actions. Full hosted tests validate integration. No production setting or deployment is changed by merging this fix.

The illustration is reconstructed from the **actual visible labels and counts**, not a screenshot of private media.