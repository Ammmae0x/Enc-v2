# Quarantine source-access replay controls

![Illustrated synthetic before and after](assets/quarantine-replay-eligibility.svg)

The backend's `is_source_access_blocked` guard retains blocked-source records. Previously the web quarantine table still labelled a mixed 2-row fixture **Replay All (2)** and presented enabled Replay buttons, even when the source-access guard would refuse a replay. Direct replay returned an unexplained conflict. The existing renderer regression now fails on the old implementation (expected Replay Eligible (1), observed Replay All (2)) and passes on the corrected implementation.

- The authoritative server projection emits an explicit boolean; the UI does not assume a generic Telegram HTTP 403 is a website source-access block or derive the action from a display category.
- A blocked row is labelled Source blocked and cannot issue a replay mutation; its record remains visible. Mixed bulk confirmation states how many jobs can be attempted and how many will remain held. When all rows are blocked, Replay Eligible (0) is disabled. Clear remains a distinct confirmed destructive action.
- A direct single-record replay of a currently blocked record returns a sanitized HTTP 409 explaining that the record is retained. Revision checks and the actual backend replay guard are unchanged.
- The existing stable render cache now includes the explicit guard flag. The harness confirms no unnecessary rebuild across 15 identical polls with 80 rows, and a changed guard at the same revision replaces obsolete controls.

Local validation: actual source-predicate and catalog function AST-isolated checks pass (3 rows, explicit 409, no command call); Node renderer fixture passes, including no unauthorized replay invocation, and Python syntax checks pass. No Railway deployment, settings, queue change, authentication implementation or retry-policy relaxation.