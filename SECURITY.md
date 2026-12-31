# Security Policy

## Supported Versions

Security fixes target the active V2 codebase on `main` (currently `v2.4.3-beta` in [`version.txt`](./version.txt)).

| Version / Branch | Supported |
| --- | --- |
| `main` (Enc-v2) | Yes |
| Dormant prototypes (`v3/`, `milestone*/`, `parity/`) | No |
| Older commits or unmaintained forks | No |

If you deploy Enc-v2, keep your instance synced with `main` (or rebuild from the pinned [`Dockerfile`](./Dockerfile)) to receive security fixes.

## Reporting a Vulnerability

Please **do not** report security vulnerabilities through public GitHub issues, pull requests, or discussions.

Report vulnerabilities privately using [GitHub Security Advisories](https://github.com/Ammmae0x/Enc-v2/security/advisories/new). Include as much of the following as you can:

- Affected component, endpoint, or Telegram command (for example, `bot/web/auth.py` or `/preset`).
- Reproduction steps or a minimal proof of concept.
- Impact assessment and any prerequisite configuration (for example, `UPLOAD_TARGETS`, `WEB_DASHBOARD_ENABLED`, or RBAC enabled).
- Commit SHA or deployment environment (Docker / Railway / local).

Enc-v2 is maintained on a best-effort open-source basis. You can expect an acknowledgement as soon as the maintainer reviews the report, followed by coordination on a fix and disclosure timeline before any public advisory is published.

## Scope

**In scope:**

- Telegram bot runtime and workers under `bot/`
- Operations Control Center Web Dashboard and Telegram Mini App under `bot/web/`
- Container packaging and build/test automation under `Dockerfile`, `scripts/`, and `.github/workflows/`

**Out of scope:**

- Third-party upstream media sites, link extractors, or external APIs outside this repository
- Dormant experimental prototypes in `v3/`, `milestone*/`, and `parity/`
- Issues caused solely by leaked `.env` secrets, weak host firewalls, or exposing the dashboard over plain HTTP

## Security Architecture Summary

Enc-v2 processes untrusted URLs, media files, and browser requests behind layered defense-in-depth boundaries:

- **Isolated `python3 -I` subprocess workers:** Media extraction (`bot/utils/ytdlp_utils.py`, `bot/utils/ytdlp_worker.py`) and optional CPU-only visual NSFW classification (`bot/utils/nsfw_visual.py`, `bot/utils/nsfw_visual_worker.py`) execute in isolated Python subprocesses managed by `bot/utils/process_lifecycle.py`. Shared registries (`bot/utils/media_registry.py`, `bot/utils/media_naming.py`) are pure stdlib with zero third-party or `bot` imports.
- **Pinned-IP SSRF validation:** Outbound HTTP requests to untrusted URLs go through `bot/utils/public_http.py` (`PublicResolver`) and `resolve_and_validate_public_http_url` (`bot/web/intake.py`). DNS caching is disabled, every resolved address is checked against forbidden/non-public IP ranges fail-closed, redirects are validated hop-by-hop (capped at 5 hops), and sensitive headers (`authorization`, `cookie`, `x-api-key`, `proxy-authorization`) are stripped on cross-origin redirects.
- **FFmpeg preset and template allowlisting:** Custom encoding commands and templates are validated in `bot/utils/preset_utils.py` and `bot/workers/encoders/encode_cmd.py`. Dangerous flags (such as `-filter_script`, `-filter_complex_script`, `-pass`, `-passlogfile`, `-pre`, `-report`, `-sdp_file`, and `-dump_attachment`), multi-output/network muxers (`tee`, `segment`, `hls`, `dash`, `fifo`, `image2`, and others), file-accessing filter keys and codec parameters (`csv`, `stats`, `analysis-save`/`analysis-load`, `qpfile`, `lut3d`, `movie`, and similar), disallowed protocols (`file:`, `http:`, `tcp:`, `concat:`, etc.), and unquoted shell operators are rejected before execution.
- **Zero-`innerHTML` Web Dashboard and Telegram Mini App CSP:** `bot/web/server.py` sends `Cache-Control: no-store`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, `X-Frame-Options: DENY` (outside Mini App framing), and a strict `Content-Security-Policy` (`default-src 'self'`, `script-src 'self'`, `object-src 'none'`, `base-uri 'none'`, `frame-ancestors 'none'`). When the Telegram Mini App is explicitly enabled, only `https://telegram.org/js/telegram-web-app.js` and Telegram `frame-ancestors` are added. Frontend modules under `bot/web/js/` build DOM exclusively via `createElement`, `textContent`, and `createElementNS` (enforced by automated tests).
- **Dashboard authentication, CSRF, and RBAC:** State-changing requests require the `X-Enc-Dashboard: 1` header plus a single validated `Origin`/`Referer` matching allowed origins (`bot/web/security.py`), alongside token-bucket request budgets. Telegram Mini App launches verify `initData` via constant-time HMAC-SHA256 with `auth_date` freshness bounds and owner allowlist checks (`bot/web/telegram_webapp.py`). Optional RBAC (`bot/web/rbac.py`) hashes scoped API keys with SHA-256 across `owner`, `admin`, `operator`, `viewer`, and `ingest` roles (with `/api/presets/save` restricted to admin/owner).
- **Redacted diagnostics and safe persistence:** `scrub_log_secrets` in `bot/utils/log_utils.py` redacts bot tokens, API keys, bearer secrets, auth headers, and signed URL query parameters from logs, tracebacks, and live rings. Web mutation audits record opaque 16-hex SHA-256 actor identifiers (`bot/web/security.py`). Legacy SQLite snapshot loads use a strict `SnapshotReader` class allowlist (`bot/utils/sqlite_state.py`), and chunked MongoDB queue blobs verify SHA-256 checksums and owner scope (`bot/utils/mongo_blob.py`).

For deployment hardening guidance (HTTPS termination, secrets handling, and backups), see [`docs/operations.md`](./docs/operations.md) and [`docs/configuration.md`](./docs/configuration.md).
