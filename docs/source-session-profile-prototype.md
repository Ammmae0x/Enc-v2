# Exact-origin cookie profile prototype (offline only)

**Not a website-login implementation.** URL intake remains public/non-paywalled only; protected, private, membership, paywall, DRM, and anti-bot flows are not introduced. The prototype is not imported by a production path and has no network, filesystem, browser, or dashboard API integration.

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
