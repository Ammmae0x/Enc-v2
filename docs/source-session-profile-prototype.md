# Exact-origin source-session security and owner review

**Historical offline prototype.** This initial validator was not a website-login implementation. The subsequent optional transport integration is described below; public/non-paywalled intake remains the default and no protected, private, membership, paywall, DRM, or anti-bot access flow is introduced.

This validator establishes a tiny, explicit security boundary useful for evaluating a future authorized-source design. It accepts only a user-provided Netscape export with the exact HTTPS host, host-only scope, Secure flag, canonical origin, default TLS port, and a maximum 1-hour explicit lifetime. Cookies cannot be serialized using pickle/deepcopy, and errors/repr avoid values. The payload is limited to 32 KiB, 64 records, and an aggregate 8 KiB header. A profile clamps both session cookies and longer-lived cookie expiry to the explicit deadline and rejects clock rewind. It does not establish that a source is public, authorized, allowed by its terms, or technically reachable.

## Threat model and transport constraints

The following is a **synthetic request sequence**, not a real site test:

| Final URL | Prototype returns Cookie? | Reason |
| --- | --- | --- |
| `https://media.example/watch` | Yes | Exact approved origin/path and lifetime |
| `https://cdn.example/fragment` | No | Different host |
| `http://media.example/watch` | No | Not HTTPS |
| `https://sub.media.example/chunk` | No | Subdomain is not the approved host |
| `https://media.example:8443/watch` | No | Different port |
| `https://media.example/watch` after expiry | No | Deadline elapsed |

This does **not** guarantee that yt-dlp itself would respect the boundary: its existing `GuardedDL.urlopen` and redirect authorization check destinations, but urllib's `HTTPCookieProcessor`, `_KeepAliveHTTPHandler._pooled_open`, the fallback HTTP handler and range/fragment paths can handle headers after the initial call. A future authenticated-only worker must remove inherited Cookie/Authorization-like headers, disable global cookie sources and response cookie adoption for that request, reconstruct only the permitted profile's Cookie value **at every final outbound request**, and ensure that no direct/mirror/gallery fallback, redirect, adapter, fragment, retry, or request diagnostic can forward or persist it. Do not pass the prototype's return value back into a global header dictionary. DNS/IP validation and TLS remain separately mandatory.

Before a real dashboard feature, explicitly authorize the supported-source policy for the chosen site and download method; do not use a login mechanism to bypass blocked content or challenges. Add a deliberate owner-only, CSRF-protected, bounded ephemeral input/revocation lifecycle, exact per-job binding and cancellation/expiry handling, no cookie or token in queue metadata, logs, backups, or worker events, and transport-level synthetic tests against the exact pinned yt-dlp networking version. If a method requires broad account credentials, cross-origin cookie sharing, CAPTCHA/DRM circumvention, or relaxing SSRF/TLS, reject it rather than weakening the boundary.

For current users, authenticate/download using the source's native supported export flow where authorized, then upload the local file to the bot. Failed jobs remain for manual review; no auto-retry is introduced here.

## Offline final-dispatch projection

The prototype also provides a fresh request header projection that **does not accept inherited headers**. A credential-bearing request without a live exact-origin/path match is rejected (returns no headers). The projection emits only the reconstructed Cookie, a fixed Accept-Encoding value and, optionally, a separately validated integer byte range. Mutating the returned dictionary cannot affect later projections. This intentionally cannot support arbitrary extractor headers, cross-origin CDN requests or ambient/browser cookies. Those limitations are required, not a reason to waive security.

Latest worker audit (main `c9c0fa1c58a070483b53aaa48d39b89ab3fbdc7f`):

* `bot/utils/ytdlp_utils.py::_spawn_worker` launches `python -I` with an isolated working directory and minimal environment, sends JSON through stdin (not argv), and terminates/reaps on failure. A future single-use profile handoff could reuse this channel with a strict small schema and no payload logging.
* `_authorize` currently allows independently validated public URLs and IPs. For a credential-bearing mode a separate scope check must distinguish URL authorization from the socket/IP audit without weakening the latter.
* `bot/utils/ytdlp_worker.py::_make_guarded_cls` hooks redirects and `GuardedDL.urlopen`, but `HTTPCookieProcessor`, `_make_keepalive_http_handler`, its proxy/fallback branches and ranged request header calculation (`ydl._calc_headers`) are downstream. Installing a check only in `urlopen` is insufficient. Do not activate the profile if even one final transport path cannot be guarded; do not allow proxy or alternative handlers to bypass the guard.
* Worker failure details currently rely on generic redaction patterns. Arbitrary cookie values might appear without a known label, so a future credential-bearing mode should suppress free-form worker errors and expose only enum status; no raw stderr should be presented.
* Worker metadata callbacks can return source-cover URLs and collection links. They must be disabled for credential-bearing mode unless separately proven free of signed/private URLs; no session material or credential-derived URLs may reach the queue, history, backups, analytics or logs.
* Profile expiration/revocation must be checked again at every final dispatch and cancellation must reap the specific worker. Do not automatically retry auth-related errors or generalize authorization to other jobs.

A real login remains blocked on explicit supported-source approval, a credential lifecycle with deterministic revocation and worker lease, full testing against the pinned yt-dlp networking implementation (including alternate/error paths), and proof that result/error metadata is safe. The practical current workflow remains native authorized download/export and upload.

## Opt-in isolated transport wiring (`yt_dlp` 2026.12.12)

An opt-in exact-origin authorized mode is wired **disabled by default** unless `YTDLP_AUTHORIZED_SOURCE_METHODS` explicitly allowlists `<method>@<exact_https_origin>` entries (currently only `exact_origin_cookie`). No passwords are requested or accepted, and no global cookie files, ambient headers, mirrors, generic KVS fallbacks, or `gallery-dl` fallbacks are used in authorized mode:

* `bot/utils/source_session_manager.py`: bounded in-memory, non-serializable, per-job session store (`MAX_SESSIONS=16`) with monotonic + wall-clock expiry, immediate worker termination on revocation, and redacted tombstones. Sessions are never persisted to SQLite, MongoDB, queue metadata, backups, logs, or telemetry.
* `bot/utils/ytdlp_utils.py`: `_resolve_cookies_and_headers(authorized_mode=True)` returns `(None, {})`; `_spawn_worker` passes the ephemeral profile solely via stdin JSON and removes it immediately after drain; `_authorize` denies RPCs on expiry/revocation; `download()` runs a single attempt with `source_cover=False`, `on_meta=None`, enum-only errors, and redacted telemetry (`host="authorized-source"`, `mode="authorized"`).
* `bot/utils/ytdlp_worker.py`: `_AuthorizedTransportGuard` + `_InertCookieJar` omit `HTTPCookieProcessor`, `ProxyHandler`, `DataHandler`, `FTPHandler`, `FileHandler`, and `UnknownHandler`; reject proxies, non-HTTPS downgrades, and `legacy_ssl_support`; strip inherited `Cookie`/`Authorization`/sensitive headers and re-project exact-origin `Cookie` + `Accept-Encoding: identity` + validated `Range` inside `_KeepAliveHTTPHandler._pooled_open` and `do_open`; strip headers on cross-origin/subdomain/non-default-port redirects; skip `opts["http_headers"]` and `info["http_headers"]`; disable `_try_generic_kvs_fallback` and third-party extractors; and suppress free-form errors/tracebacks/metadata.
* `bot/web/server.py`, `bot/web/rbac.py`, `bot/web/js/views/settings.js`: owner-only RBAC + CSRF endpoints (`/api/settings/source-sessions`, `/create`, `/revoke`, `/replay`) returning enum-only errors and status labels (`authorization required` / `unauthorized source` / `authorized supported session` / `expired`) with selective single-job replay only after verified allowed access.



### P0 replay durability and recovery

The owner-only selective replay supports both ordinary Failed Jobs and held Quarantine entries. A stale store revision, ambiguous identity, duplicate queue ID/active unique ID, or failed persistence rejects the replay; other failed entries are untouched. Queue persistence includes only the non-secret `source_auth_required`, `source_auth_origin`, `source_auth_method` and `source_auth_job_id` marker atomically **before** binding the in-memory lease. No session ID, cookie values, tokens, or authorization headers are persisted. A process restart, consumed/expired/revoked session, missing binding or wrong exact origin/method fails closed; neither public/global cookies, direct HTTP, qBittorrent/aria2, mirrors nor automatic network retries may substitute. A new explicitly authorized supported session is required for a fresh selective retry; do not remove the marker to force a download.

The isolated final transport accepts only bodyless GET/HEAD requests (no nonzero Content-Length, Transfer-Encoding, proxies, insecure TLS, or cross-origin credential forwarding). Downloads with no explicit height still require the authorized transport. Regression tests cover both Failed Jobs/Quarantine replay, stale revisions, failed store commit rollback, crash between queue commit and lease bind, restart with the marker and empty store, repeated revoked/consumed checkout, explicit method/body restrictions, and cross-origin redirects. These synthetic tests establish the implemented boundaries, not permission or live compatibility for any particular source.

Keep the environment allowlist empty by default. Any later owner-approved configuration must identify a lawful supported exact HTTPS origin and download method and be tested with a small authorized sample during a safe maintenance window. Authentication-required failures remain preserved for review, not bulk retried.

A **partial or malformed** persisted authorization marker is also restrictive: presence of any reserved `source_auth_*` marker key is sufficient to prevent public transport. False, null, empty or zero values are not proof of an unrestricted job. All 16 key/value combinations are regression-tested to deny checkout without a complete, valid binding; ordinary unmarked queue metadata keeps its existing public behavior.

## Owner review when authorization is disabled

![Source Access review illustration: disabled state now shows blocked origin counts but exposes no session creation or replay controls](source-access-review.svg)

Settings → Source Access now displays a read-only origin-grouped summary of blocked jobs even when no authorized method is configured. A missing/unsupported HTTPS origin is counted separately. This is a review list, **not a list of supported sites** or proof that downloads are permitted. No credentials are visible, no session is created, and no job is retried by opening the panel. When a supported exact origin is explicitly approved and configured, only eligible individual jobs can use the existing session controls. The dashboard filename privacy preference also applies to job names in the panel and its replay confirmation.

The accompanying figure illustrates synthetic domains and counts, not live private data. No deployment variables, source policies or runtime defaults change.

## Extended 7-state Source Access workflow & hardening

![Source Access dashboard workflow diagram showing all seven states, sample connection testing, atomic renewal, selective replay with duplicate checks, and fail-closed revocation](source-access-dashboard-workflow.svg)

* **Seven dashboard states**: `Public access`, `Login required`, `Session active`, `Expired`, `Revoked`, `Unsupported`, and `Policy restricted`, mapped consistently between `bot/utils/source_session_manager.py`, `bot/web/server.py`, and `bot/web/js/views/settings.js`.
* **Owner-only lifecycle endpoints** (all under the costly rate-limit bucket, `X-Enc-Dashboard` CSRF-checked, audit-targeted):
  * `GET /api/settings`: exposes `source_access_owner` so non-owners never see the `Source Access` action.
  * `GET /api/settings/source-sessions`: returns `origin_groups`, canonical static error summaries (no historical raw reason text), per-job `login_eligible` and `eligibility.blockers` (`already_queued`, `duplicate_uid`, `needs_batch_selection`, `snapshot_unavailable`, `origin_unsupported`, `policy_restricted`), `active_count`, `active_sessions`, and `recent_events`.
  * Policy/age/DRM/paywall/geo/challenge/403 failures remain visible but cannot create, renew, test or replay a session merely because the origin is allowlisted. Only ordinary authentication failures (or explicitly marked expired authorized jobs) qualify.
  * `POST /api/settings/source-sessions/create`: enforces 80 KiB JSON wrapper cap (≤32 KiB ASCII Netscape cookie payload), canonical exact HTTPS origin check, non-destructive `MAX_SESSIONS` limit check, and supersedes prior unbound leases for the same `(origin, job_id)`.
  * `POST /api/settings/source-sessions/test`: runs an exact-origin sample probe via `extract_collection(..., max_items=1, timeout=20.0, authorized_session=lease)` and records `test_status` + `tested_at` without leaking raw HTML, URLs, or secrets.
  * `POST /api/settings/source-sessions/renew`: validates a refreshed cookie export first, then atomically swaps an unbound lease even when `MAX_SESSIONS` is full, leaving the prior lease intact on validation errors. Bound jobs cannot be renewed or tested concurrently; the endpoint returns 409 without altering the lease.
  * `POST /api/settings/source-sessions/revoke`: records sticky `revoked` tombstones (distinct from `expired`) and terminates active workers; `release_queue_job(consume=False)` clears `bound_queue_id` on rollback.
* **Defense-in-depth hardening**:
  * Dot-segment normalization (`posixpath.normpath`) prevents `/watch/../public` cookie path traversal; extended private suffixes (`.lan`, `.home`, `.test`, `.onion`, `.localdomain`) are rejected.
  * `math.isfinite()` clock checks in both `AuthorizedSourceLease.is_expired()` and `_AuthorizedTransportGuard.is_live()` fail closed on `NaN`/`±Inf`.
  * `_build_no_alpn_ssl_context()` enforces `TLSVersion.TLSv1_2` unconditionally, including LibreSSL builds.
  * `Dispatch.start3()` blocks `source_auth_*` marked jobs directly from direct/public transport; worker HTML challenge pages in authorized mode emit enum-only `auth_blocked`.
  * `store.js` masks `origin`, `source_name`, `allowlisted_origins`, and `name` when `dashboard_hide_filenames` is enabled; `api.js` passes only allowlisted `SAFE_ERROR_CODES` enums.
  * `source_access_status()` now reflects `authorized_mode_enabled` accurately while keeping `YTDLP_AUTHORIZED_SOURCE_METHODS` empty by default.
