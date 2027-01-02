# Source Compatibility & Failure Diagnostic Matrix

> **Environment note:** Live Railway deployment logs and live failed-job metadata were not attached to this development environment. Historical observations below reference only the previously committed redacted docs in `docs/source-access-replay-gate.md`, `docs/source-failure-quick-retry.md`, and `docs/research/*.md`. No live credentials, settings, queue entries, or Railway deployments were touched.

## Diagnostic Fixture Results (Before vs After, Reproducible Local Fixtures)

Tested against `tests/test_download_diagnostics_matrix.py` (21 parameterized classification cases + 9 live local `aiohttp` HTTP fixture cases + 10 permanent-download retry cases):

| Fixture Scenario | Before (`origin/main`) | After (PR 2) | Login Eligible? | Auto-Retry? |
|---|---|---|---|---|
| `HTTP 403` + `"Signature expired"` | `forbidden` / `auth_or_policy` (status guard dropped message) | `expired_or_404` / `permanent_source_gone` | No | No |
| `HTTP 403` + `"NoSuchKey"` | `forbidden` / `auth_or_policy` | `expired_or_404` / `permanent_source_gone` | No | No |
| `HTTP 403` + `"rate limit exceeded"` (explicit status=403) | `forbidden` / `auth_or_policy` | `forbidden` (explicit HTTP 403 boundary preserved; never login-eligible) | No | No |
| `"rate limit exceeded"` (no explicit 403) | `rate_limited` / `cdn_rate_limit` | `rate_limited` / `cdn_rate_limit` | No | Bounded host retry |
| `HTTP 403` (generic datacenter IP block) | `forbidden` / `auth_or_policy` (exposed as login candidate) | `forbidden` / `auth_or_policy` | No | No |
| `"Failed to load cookies file"` | `cookie_required` (bare `"cookies"` match) | `cookie_config_error` / `permanent_source_gone` | No | No |
| `"Cloudflare 503 Service Unavailable"` | `js_wall` / `auth_or_policy` (permanent) | `rate_limited` / `cdn_rate_limit` | No | Bounded host retry |
| `"DRM protected Widevine stream"` | `failed` → `TRANSIENT_NET` (retried + quick-codec buttons) | `drm_protected` / `auth_or_policy` | No | No |
| `"HTTP download truncated (403/1000 bytes)"` | `auth_or_policy` (`is_source_access_blocked=True`) | `CORRUPT_MEDIA` / `permanent_source_gone` | No | No |
| `"redirect policy rejected"` | `auth_or_policy` (bare `"policy"` match) | Not `auth_or_policy` | No | No |
| `"yt-dlp failed... Check the URL, height cap..."` | Poisoned into `height_cap` on reclassification | `failed` (neutral wording) | No | No |
| `"HTML5 player unsupported"` | `non_video` (bare `"html"` match) | `unsupported` / `permanent_source_gone` | No | No |
| `"Disk quota exceeded (EDQUOT)"` | `rate_limited` (bare `"quota"` match) | `disk_space` / `disk_pressure` | No | Job scope only |
| `"Invalid URL: missing scheme"` | `CODEC_CONFIG` / `TRANSIENT_NET` (retried) | `malformed_url` / `permanent_source_gone` | No | No |
| `"Unsupported URL"`, `"Live stream"`, `"TLS error"`, `"No formats found"` | `is_transient=True` on `DOWNLOAD` record | `PERMANENT_DOWNLOAD`, `is_transient=False` | No | No |
| `"Sign in to view"` / `HTTP 401 Unauthorized` | `cookie_required` / `auth_required` | `cookie_required` / `auth_required` | **Yes** | No |

**Reproducible fixture misclassification rate on the 13 false-login / false-transient cases:**
- Before (`origin/main`): **13 / 13 (100%)** misclassified or leaked into `is_transient=True` / false `auth_or_policy`
- After (PR 2): **0 / 13 (0%)** in `tests/test_download_diagnostics_matrix.py`

## Source-by-Source Compatibility Matrix

| Source / Family | Root Cause of Failures | Supported Public Method | Fix Implemented (PR) | Tests | Remaining Limitations |
|---|---|---|---|---|---|
| **Direct HTTPS media URLs** | Truncated 206 zero-sleep loop, `TimeoutError` restart from byte 0, missing `Last-Modified`/strong `ETag` checks, cross-origin `Referer`/`Origin` leak, missing `O_NOFOLLOW`, `http_status` dropped on telemetry | Direct SSRF-safe HTTP(S) streaming & ranged GET (`download_direct.py`) | PR 1: `O_NOFOLLOW`, ETag/`Last-Modified` validation, `TimeoutError` flush+resume, bounded 206 sleep, cross-origin header strip, `Content-Encoding` check, `http_status` telemetry. PR 2: anchored HTTP status regex. | `tests/test_public_download_compat.py`, `tests/test_direct_range_validation.py`, `tests/test_download_diagnostics_matrix.py` | Cookie-jar isolation on `http_pool.py` tracked in open PR #1260; non-resume servers still restart from byte 0. |
| **PornHub profiles / videos** | Unbounded HTML reads, AJAX `more_data_url` page 3+ broken pagination, cross-origin `data-url` swap, `/video/show` & `/embed/` missed, case-sensitive integer-only `Retry-After`, age cookies sent on `pornhubpremium.*` | Built-in `PornHubProfileIE` + `yt-dlp` `PornHubIE` (public non-paywalled only) | PR 1: `_BoundedWebpageReader` (4 MiB cumulative), full AJAX pagination loop + same-origin check, `_ignore_depth` guard, HTTP-date/float `Retry-After` (long delays >15s surfaced), URL canonicalization for `/video/show` & `/embed/`. | `tests/test_public_download_compat.py`, `tests/test_pornhub_profile_and_batch_enqueue.py` | Paid/fan-only/region-blocked/private items remain unsupported without authorized owner session; free-site age cookies never grant account access. |
| **Bunkr files & albums** | Unchecked `http://` `signUrl`, `TypeError` on non-numeric legacy decrypt timestamp, `var`-only double-quote JS regexes, missing `Content-Length` pre-check on album pages | `BunkrIE` / `BunkrAlbumIE` + mirror failover (`host_circuit_breaker.py`) | PR 1: HTTPS-only `signUrl`, `TypeError` catch, `var`/`let`/`const` + single/double quotes, `Content-Length` pre-check, domain registry drift test, mirror-aware scheduling past cooling primary host. | `tests/test_public_download_compat.py`, `tests/test_bunkr_large_album_scale.py`, `tests/test_filehost_and_speed.py` | DDoS-Guard/Turnstile challenges return `js_wall` and are never bypassed; very large albums still bounded by `MAX_PLAYLIST_ITEMS_LIMIT=50000`. |
| **Gofile folders & files** | Bare `"401"`/`"403"` substring in content IDs triggered false token refresh; folder recursion lacked cycle & request caps | `GofileIE` (public guest API token) | PR 1: status-anchored refresh check, `visited` folder cycle guard, 64 sub-folder API request cap, cumulative `_BoundedResponseReader`. | `tests/test_public_download_compat.py`, `tests/test_filehost_and_speed.py` | Password-protected/private folders require owner-provided export; process-local guest token still refreshed per isolated worker spawn. |
| **Filester** | `http://` fallback accepted for CDN `server` URL | `FilesterIE` + mirror failover | PR 1: require `https://` for CDN `server` (else use HTTPS fallback). | `tests/test_public_download_compat.py`, `tests/test_filehost_and_speed.py` | Rate-limited / challenge-gated links stay parked with `Retry-After` respect. |
| **Generic `yt-dlp` extractors** | Floating `yt-dlp` version range risking broken monkey-patches, deprecated `hls_prefer_native`, mis-parsed `format_sort`, 6120s default `extract_collection` timeout, `extractor_retries=3` leak in auth mode, single-hop exception metadata, `410 Gone` retried | Pinned `yt-dlp==2026.12.12` in isolated `python3 -I` worker (`ytdlp_worker.py`) | PR 1: exact pin + compatibility smoke test, `external_downloader: {"m3u8": "native"}`, clean `format_sort`, `extractor_retries: 0` & no portrait retry in auth mode, 600s extract cap, `TimeoutError` caught in `intake_urls.py`, 6-hop `http_status`/`Retry-After` extraction, public opener stripped of `Data`/`FTP`/`Unknown` handlers, public redirect header strip. | `tests/test_public_download_compat.py`, `tests/test_ytdlp_smart_intake.py`, `tests/test_ytdlp_worker_diagnostics.py` | `js_runtimes` remains `{}` intentionally to preserve subprocess isolation and 1 GB RAM / 2 vCPU Railway budget — sites requiring external JS n-sig solving remain unavailable without native export/upload. |
| **DRM / Paywalls / Geo / CAPTCHA / JS-Challenge** | Previously mislabeled or collapsed with login-required; per-item errors tripped host-wide breaker | Not supported for automated bypass; use source's native download/export + upload | PR 1: per-item errors (`paywall`, `drm`, `login required`, `private video`) return `None` in `_failure()`. PR 2: explicit `drm_protected` category and `is_login_eligible_for_auth_session()` excludes non-login blocks. | `tests/test_public_download_compat.py`, `tests/test_download_diagnostics_matrix.py` | Automated DRM/paywall/CAPTCHA/anti-bot bypass is strictly prohibited by design. |
| **`gallery-dl` / image-host fallback** | Unused `register_fallback_extractor()` hook | Not installed in Railway image | Intentionally omitted from `requirements.txt` to avoid unvalidated persistent dependencies within 1 GB RAM budget. | — | Only direct HTTP and `yt-dlp==2026.12.12` run in production today. |

## P0 Root-Cause Mission Results (PR #1279, PR #1280, and Offline E2E Matrix)

### Architecture & Measured Benchmark Plots

- Pipeline architecture: [source-access-pipeline.svg](assets/source-access-pipeline.svg)
- Before/after classification accuracy & RAM/CPU/latency chart: [source-classification-before-after.svg](assets/source-classification-before-after.svg)

![Enc-v2 Source Access Pipeline](assets/source-access-pipeline.svg)

![Before vs After Classification Benchmark](assets/source-classification-before-after.svg)

### Before vs After Classification Matrix (PR #1279, `n = 19` Synthetic Cases)

Measured offline via `python3 -I` comparing `origin/main` against `fix/source-classification-and-login-false-positives`:

| Case | Before (`origin/main`) | After (PR #1279) | Canonical Code | Login Eligible? |
|---|---|---|---|---|
| Anti-bot `"confirm you're not a bot"` + `--cookies` | `cookie_required` (false) | `js_wall` | `CAPTCHA_OR_ACCESS_POLICY_BLOCK` | No |
| Anti-bot curly apostrophe (`\u2019`) + `--cookies` | `cookie_required` (false) | `js_wall` | `CAPTCHA_OR_ACCESS_POLICY_BLOCK` | No |
| Video ID containing `"login"` + extract error | `cookie_required` (false) | `extractor_no_formats` | `PUBLIC_METADATA_CHANGED` | No |
| Video ID containing `"cookie"` + HTTP 403 | `forbidden` | `forbidden` | `FORBIDDEN_UNCLASSIFIED` | No |
| Hedged `"may require login or cookies"` | `cookie_required` (false) | `failed` | `UNCLASSIFIED` | No |
| `"Redirection detected; the video may be deleted or require login"` | `expired_or_404` | `expired_or_404` | `MISSING_OR_EXPIRED_MEDIA` | No |
| `JSONDecodeError` layout change | `failed` | `extractor_no_formats` | `PUBLIC_METADATA_CHANGED` | No |
| `"Unable to extract flashvars"` + `--cookies` | `cookie_required` (false) | `extractor_no_formats` | `PUBLIC_METADATA_CHANGED` | No |
| `"HTTP download truncated (403/1000 bytes)"` | `forbidden` | `corrupt_media` | `CORRUPT_MEDIA` | No |
| HTTP 403 + `"expired signature"` | `forbidden` | `expired_or_404` | `MISSING_OR_EXPIRED_MEDIA` | No |
| HTTP 403 + `"link has expired"` | `forbidden` | `expired_or_404` | `MISSING_OR_EXPIRED_MEDIA` | No |
| HTTP 401 + `"Sign in required"` | `cookie_required` (shadowed) | `auth_required` | `AUTH_REQUIRED_CONFIRMED` | Yes |
| HTTP 401 + `"Your session has expired"` | `cookie_required` (shadowed) | `session_expired` | `SESSION_EXPIRED` | No |
| `"requires a subscription"` | `failed` | `paywall` | `DRM_PAYWALL_GEO_RESTRICTED` | No |
| `"only available to subscribers"` | `failed` | `paywall` | `DRM_PAYWALL_GEO_RESTRICTED` | No |
| `"Gofile content is private"` | `failed` | `cookie_required` | `AUTH_REQUIRED_CONFIRMED` | Yes |
| Generic HTTP 403 + `--cookies` hint | `forbidden` | `forbidden` | `FORBIDDEN_UNCLASSIFIED` | No |
| `"only available for registered users"` | `cookie_required` | `cookie_required` | `AUTH_REQUIRED_CONFIRMED` | Yes |
| HTTP Error 403 + `"Please sign in with cookies"` | `cookie_required` | `cookie_required` | `AUTH_REQUIRED_CONFIRMED` | Yes |

- **Exact match:** `5 / 19 (26.3%)` before → `19 / 19 (100.0%)` after PR #1279.
- **False `cookie_required` / `auth_required` classifications:** `6 / 19 (31.6%)` before → `0 / 19 (0.0%)` after PR #1279.

### Offline Measurements (Linux devbox, Python 3.12.16)

- **`classify_media_error()` overhead:** `40.75 µs/call` (`origin/main`) → `45.58 µs/call` (PR #1279), `+4.83 µs/call`; `42.77 ms` CPU for 950 calls; `19.07 MiB` peak RSS inside `python3 -I`.
- **12,000-item queue `collect_existing_dedup_keys()` stress:** `679.02 ms` wall (`677.92 ms` CPU); RSS `83.60 MiB → 85.35 MiB` (`+1.75 MiB` delta, ~`8.3%` of 1 GiB Railway target).
- **`yt-dlp` pin check:** `yt-dlp==2026.12.12` verified via GitHub Releases API as latest official stable release (`published_at=2026-12-13T00:16:44Z`, 1,755 extractors; no built-in Gofile/Bunkr/Filester extractors, handled by `bot/utils/filehost_extractors.py`). Left pinned.
- **Offline HTTP/HTTPS TLS matrix (`tests/test_source_access_offline_matrix.py`):** 11/11 passing (`4.24s`), including strict loopback TLS 1.2+ verification and untrusted-cert rejection, 403/401/429+`Retry-After`, expiring public signed URL refresh, truncated 206 resume & ETag drift, cross-origin redirect header stripping, bulk independent single+playlist resolution, slow-host fairness, revoked/expired/renewed authorized sessions, cancellation cleanup, Mongo unknown ACK fail-closed retention, and 12k queue stress.

### Unverified Live Assumptions

- Live Railway logs supplied for Jan 1 14:00 UTC–Jan 2 02:32 UTC are redacted and do **not** identify failing hostnames; no specific site is claimed to have failed in production.
- The running Railway deployment predates `main` (and PRs `#1279` and `#1280`); exact live deployment commit SHA, runtime cookie configuration, and actual live failure mix remain unverified until the owner agent inspects post-deploy stage telemetry.
- The ~12 min and ~15 min quiet intervals (01:28→01:43, 02:10→02:22 UTC) are not proof of hangs; PR `#1280`'s bounded stage telemetry (`preflight_ms`, `resolve_ms`, `download_ms`, `merge_ms`, `verify_ms`, `cooldown_defer`, `backoff`) is required to measure live stage timings after merge/deploy.
- Benchmarks above ran on Python 3.12.16 on the development VM (CI runs Python 3.13; Railway runs Fedora 42 / Python 3.13 inside a 1 GB cgroup v2 / 2 vCPU container).
- Note on single-packet truncated TCP EOF: when a server flushes `< Content-Length` bytes and closes immediately in one socket read before the first `aiohttp` consumer read, `ClientPayloadError` surfaces without flushing a partial `.part` file for 206 resume (fails closed without corrupt output).
- No production settings, deployments, credentials, or queues were modified.

