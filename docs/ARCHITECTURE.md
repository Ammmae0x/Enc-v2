# Enc-v2 Architecture Guide

Enc-v2 is a single-node, Telegram-first media encoding and operations platform built on Python 3.11+ (CI and container target Python 3.13), `wzgram`, `aiohttp`, FFmpeg 8.x (`8.1` pinned in [`Dockerfile`](../Dockerfile)), SQLite WAL, optional MongoDB, and a zero-build vanilla ES JavaScript Operations Control Center.

This guide documents the active V2 architecture under `bot/`. For dormant exploratory prototypes (`v3/`, `milestone1/`–`milestone7/`, `parity/`), see the repository layout note at the bottom.

## 1. End-to-End Media Pipeline

Every job moves through five explicit stages orchestrated by `bot/workers/auto/` with optional `PIPELINE_OVERLAP` prefetch and upload overlap:

```mermaid
flowchart LR
    subgraph Intake["1. Intake & Admission"]
        TG["Telegram files / commands"]
        URL["Direct links / yt-dlp / RSS"]
        TOR["Magnets / Torrents (Aria2 / qBit)"]
        WEB["Dashboard / Mini App API"]
    end

    subgraph Queue["2. Queue & Download / Prefetch"]
        SCH["Bounded Queue & Scheduler"]
        DL["Download & Prefetch Workers"]
        ISO["python3 -I Extractor Worker"]
    end

    subgraph Encode["3. cgroup-Aware FFmpeg 8.x"]
        GOV["RAM Governor & PSI Check"]
        STG["Optional tmpfs Staging"]
        FF["FFmpeg 8.1 Encode / Remux"]
    end

    subgraph Verify["4. Verification"]
        VAL["Media Profile, Size & Output Guards"]
        DIFF["Optional Compare / SSIM / PSNR / VMAF"]
    end

    subgraph Deliver["5. Dual Delivery & Receipts"]
        COORD["UploadCoordinator"]
        TGOUT["Telegram Upload"]
        TURBO["TurboViPlay Upload"]
        RCP["Per-Destination Receipts"]
    end

    TG & URL & TOR & WEB --> SCH
    SCH --> DL
    DL -.-> ISO
    DL --> GOV
    GOV --> STG --> FF
    GOV --> FF
    FF --> VAL
    VAL -.-> DIFF
    VAL --> COORD
    COORD --> TGOUT & TURBO
    TGOUT & TURBO --> RCP
```

- **Intake & admission** (`bot/workers/handlers/queue_enqueue*.py`, `bot/web/intake*.py`, `bot/utils/autorule_utils.py`, `bot/utils/rss_utils.py`): Normalizes inputs, applies declarative autorules and presets, and enforces queue admission bounds at up to 50,000 entries.
- **Download & prefetch** (`bot/workers/downloaders/`): Supports Telegram media (`tg_gate.py` with AIMD `GetFile` pacing), direct HTTP (`public_http.py`), Aria2/qBittorrent torrents, and `yt-dlp` extraction via an isolated `python3 -I` subprocess (`bot/utils/ytdlp_worker.py`). Lookahead prefetch respects `prefetch_max_ram_pct` so active encodes keep priority.
- **cgroup-aware FFmpeg 8.x encode** (`bot/workers/encoders/`, `bot/workers/auto/transcode_encode*.py`, `bot/utils/encode_ram_governor.py`, `bot/utils/encode_staging.py`): Reads cgroup v2 limits, anonymous/shmem accounting, and PSI pressure (`some`/`full` avg10) before launching FFmpeg. Optional `/dev/shm` staging runs only when explicit tmpfs headroom rules pass. Active codecs are never reconfigured mid-encode; OOM events trigger a 10-minute cooldown and optional low-memory HEVC fallback.
- **Verification & diagnostics** (`bot/workers/auto/transcode_post.py`, `bot/workers/auto/transcode_delivery.py`, `bot/utils/av1_adaptive_preview.py`): Validates output existence, probes streams/duration, evaluates `BLOAT_GUARD` / `MAX_OUTPUT_RATIO` and larger-output policies, and supports report-only AV1 adaptive previews (`av1_lossless_stage.py`, `av1_full_scout.py`, `av1_shared_scout.py`).
- **Dual delivery & per-destination receipts** (`bot/workers/auto/pipeline.py`, `bot/workers/uploaders/coordinator.py`, `bot/workers/uploaders/receipts.py`): Reuses a single encoded artifact across `telegram`, `turbo`, or `telegram,turbo` with failure isolation and bounded streaming uploads. Local artifacts are cleaned up only after selected destinations settle; pending receipts trigger owner reconciliation rather than silent duplicate removal.

## 2. Storage & Durability Model

Enc-v2 runs either standalone on SQLite WAL (`bot_state.sqlite3`) or backed by MongoDB when `DATABASE_URL` is configured. Both backends preserve queue state, metadata, batches, and delivery receipts across crashes and restarts.

```mermaid
flowchart TB
    subgraph Runtime["Single-Node Bot Process"]
        MEM["In-Memory Queue & Metadata"]
        LOCK["queue_lock & Serialized Writers"]
        REC["Startup Crash Recovery"]
    end

    subgraph SQLite["Local SQLite WAL Backend"]
        SWAL["WAL Mode (busy_timeout=5000, synchronous=NORMAL)"]
        TAG["Tagged JSON Codec (pack / unpack)"]
        ALLOW["SnapshotReader Legacy Pickle Allowlist"]
    end

    subgraph Mongo["Optional MongoDB Backend (50k-job Scale)"]
        ROOT["Root Document (_enc_queue_revision CAS)"]
        ZLIB["zlib level-1 Compression"]
        CHUNKS["4 MiB Chunks + SHA-256 Manifest"]
        PRUNE["Owner-Scoped Generation Pruning"]
    end

    MEM --> LOCK
    LOCK --> SWAL
    SWAL --> TAG
    ALLOW -.-> SWAL
    LOCK --> ZLIB
    ZLIB -->|"<= 4 MiB"| ROOT
    ZLIB -->|"> 4 MiB"| CHUNKS --> ROOT
    ROOT --> PRUNE
    SWAL & ROOT --> REC --> MEM
```

- **50,000-job chunked MongoDB manifests** (`bot/utils/mongo_blob.py`, `bot/utils/db_utils.py`):
  - Serialized payloads are compressed with `zlib` (level 1). Blobs above 4 MiB (`DEFAULT_CHUNK_BYTES`) are split into generation-scoped `queue_chunk` documents (`chunk:<field>:<gen>:<idx>`) with a SHA-256 digest in the manifest.
  - Chunks are staged and acknowledged *before* the root manifest switches to the new generation; failed writes prune only the staged generation.
  - Root writes settle against the observed `_enc_queue_revision` predicate (compare-and-swap) to prevent stale concurrent overwrites. Old unowned chunks stay readable while writers prune only owned superseded generations.
- **SQLite WAL local store** (`bot/utils/sqlite_state.py`):
  - Uses one serialized connection with `PRAGMA journal_mode=WAL`, `PRAGMA synchronous=NORMAL`, and `PRAGMA busy_timeout=5000`.
  - Encodes Python state via an explicit tagged JSON codec (`pack`/`unpack`) supporting `dict`, tuples, sets, `bytes`, timestamps, `Qbit_c`, and `SimpleNamespace`.
  - Legacy pickle migration uses `SnapshotReader`, a restricted `CompatUnpickler` allowing only an explicit type allowlist.
- **Crash recovery & delivery receipts** (`bot/workers/uploaders/receipts.py`, `bot/startup/before.py`, `bot/startup/after.py`):
  - Delivery intent and acknowledgements persist in queue metadata (`delivery_receipts_v1`), keyed by SHA-256 over job, source, recipe, options, destination, and endpoint (including split-upload checkpoints).
  - Rows carrying unsettled receipts (`pending: True`) are excluded from automatic duplicate removal until retried or reconciled by an owner.

## 3. Security & Isolation Boundaries

Enc-v2 enforces fail-closed trust boundaries between untrusted external content, browser clients, local subprocesses, and host credentials.

```mermaid
flowchart LR
    subgraph Untrusted["Untrusted Inputs"]
        UURL["External URLs / Feeds"]
        UMED["Uploaded / Fetched Media"]
        UCMD["Custom FFmpeg Templates"]
        UBRW["Browser / Mini App Requests"]
    end

    subgraph Boundaries["Defense-in-Depth Boundaries"]
        SSRF["PublicResolver & Redirect Guard (public_http.py)"]
        ISOL["python3 -I Isolated Workers (ytdlp / nsfw)"]
        ALLOW["FFmpeg Flag, Muxer & Protocol Allowlist (preset_utils.py)"]
        AUTH["CSRF, Origin, HMAC initData & RBAC (bot/web/)"]
        SCRUB["scrub_log_secrets & Opaque Audit IDs"]
    end

    subgraph Core["Privileged Runtime"]
        BOT["Bot Event Loop & Queue State"]
        FS["Scoped Temp & Output Workspace"]
        SECRETS["BOT_TOKEN / API Keys / DB URI"]
    end

    UURL --> SSRF --> ISOL
    UMED --> ISOL
    UCMD --> ALLOW --> BOT
    UBRW --> AUTH --> BOT
    ISOL --> FS
    BOT -.-> SCRUB
    SECRETS -.->|"Never emitted"| SCRUB
```

- **Isolated `python3 -I` subprocesses:** `ytdlp_worker.py` (media extraction across 7,118 registry domains) and `nsfw_visual_worker.py` (optional CPU-only ONNX classifier) run in isolated Python mode under `bot/utils/process_lifecycle.py` (POSIX session groups for clean cancellation/timeout teardown). Pure-stdlib `media_registry.py` and `media_naming.py` keep parent and worker contracts identical with zero external imports.
- **Pinned-IP SSRF validation** (`bot/utils/public_http.py`, `bot/web/intake.py`): Disables DNS caching, checks every resolved IP via `PublicResolver` against forbidden/private ranges fail-closed, validates redirects hop-by-hop (maximum 5), and strips `authorization`, `cookie`, `x-api-key`, and `proxy-authorization` on cross-origin redirects.
- **FFmpeg command & preset allowlisting** (`bot/utils/preset_utils.py`, `bot/workers/encoders/encode_cmd.py`): Rejects unquoted shell operators, disallowed protocols (`file:`, `http:`, `tcp:`, `concat:`, etc.), unsafe flags (`-filter_script`, `-pass`, `-passlogfile`, `-pre`, `-report`, `-sdp_file`, `-dump_attachment`), unsafe muxers (`tee`, `segment`, `hls`, `dash`, `fifo`, `image2`), and file-accessing filter keys or codec params (`csv`, `stats`, `analysis-save/load`, `qpfile`, `lut3d`, `movie`).
- **Authentication, CSRF & RBAC** (`bot/web/auth.py`, `bot/web/security.py`, `bot/web/rbac.py`, `bot/web/telegram_webapp.py`):
  - Writes require `X-Enc-Dashboard: 1` plus a single validated `Origin`/`Referer` matching allowed origins, guarded by per-scope token-bucket budgets.
  - Telegram Mini App launches verify `initData` with constant-time HMAC-SHA256, `auth_date` expiry (300s default, 60s max future skew), and the `OWNER` allowlist.
  - Optional RBAC stores SHA-256-hashed scoped API keys (`enc_<id>_<secret>`) across `owner`, `admin`, `operator`, `viewer`, and `ingest` roles.
- **Redacted diagnostics:** `scrub_log_secrets` (`bot/utils/log_utils.py`) masks tokens, API keys, bearer headers, cookies, and signed URL parameters before emission. Mutation audits (`bot/web/security.py`) store 16-hex SHA-256 opaque actor IDs in a bounded 500-entry ring.

## 4. Operations Control Center & Telegram Mini App

The web dashboard and Telegram Mini App share one `aiohttp` server (`bot/web/server.py`) and one modular vanilla ES JavaScript frontend (`bot/web/js/`, 18 modules, no bundler or runtime framework).

```mermaid
flowchart TB
    subgraph Clients["Clients"]
        BRW["Desktop / Mobile Browser (PWA)"]
        TMA["Telegram Mini App (/dashboard)"]
    end

    subgraph Edge["Security & Auth Middleware (bot/web/)"]
        CSP["Strict CSP + No-Store Headers"]
        GATE["Session Cookie / Bearer / HMAC initData"]
        RBAC["RBAC Role Check & Rate Budgets"]
    end

    subgraph Server["aiohttp Control Plane"]
        SSE["Coalesced SSE Stream (/api/stream)"]
        API["REST API (docs/openapi.yaml)"]
        MEDIA["Thumbnail, Storyboard & Range Playback"]
        STATIC["Vanilla ES Modules (bot/web/js/)"]
    end

    subgraph Views["Frontend Views (Zero innerHTML)"]
        V1["Overview & Cockpit"]
        V2["Queue & Bulk Controls"]
        V3["History, Watch & Timeline"]
        V4["Live / Compare & Studio"]
        V5["RSS, Workflows & Settings"]
    end

    BRW & TMA --> CSP --> GATE --> RBAC
    RBAC --> SSE & API & MEDIA & STATIC
    STATIC --> V1 & V2 & V3 & V4 & V5
    SSE -.-> V1 & V2 & V4
    API -.-> V1 & V2 & V3 & V4 & V5
    MEDIA -.-> V3 & V4
```

- **Strict CSP & zero `innerHTML`:** Standard responses enforce `default-src 'self'; script-src 'self'; object-src 'none'; style-src 'self'; img-src 'self' data: blob:; frame-ancestors 'none'; base-uri 'none'; form-action 'self'`. Enabling `telegram_webapp_enabled` permits only `https://telegram.org/js/telegram-web-app.js` and Telegram `frame-ancestors`. All DOM nodes are built via `createElement`, `textContent`, and `createElementNS` (`bot/web/js/ui.js`).
- **Coalesced live updates:** `_OverviewSampler` in `bot/web/server.py` shares only in-flight SSE snapshots across subscribers (never stale completed snapshots), keeping telemetry overhead flat at scale.
- **API contract:** See [`docs/openapi.yaml`](./openapi.yaml) (OpenAPI 3.1.0) for endpoints including queue management, reconciliation, history/media streaming, presets, autorules, RSS, workflows, and diagnostics.

## 5. Repository Layout

| Path | Role |
| --- | --- |
| `bot/` | Active V2 Telegram bot runtime, config, startup/recovery, and 204 Python modules |
| `bot/workers/` | Pipeline orchestrator, downloaders, FFmpeg encoders, Telegram handlers, and uploaders |
| `bot/utils/` | Storage (`mongo_blob.py`, `sqlite_state.py`), RAM governor, SSRF guard, pure-stdlib registries, AV1 preview, and logging |
| `bot/web/` | Operations Control Center `aiohttp` backend, RBAC/auth/CSP, and 18 vanilla ES JS modules |
| `tests/` | 753 Python test files plus Node/CJS dashboard regressions (run across 7 CI shards) |
| `scripts/` | CI dependency/cache/sharding helpers and standalone `transcribe_video.py` |
| `docs/` | Operator guides, OpenAPI 3.1 spec, AV1 research reports, and `docs/archive/` |
| `v3/`, `milestone1/`–`milestone7/`, `parity/`, `ARCHITECTURE_V3.md` | Dormant experimental prototypes excluded from Docker builds and release archives (`ARCHITECTURE_V3.md` remains at root because `milestone3/contracts.py` and `milestone7/ledger.py` read it) |

## Further Reading

- [`docs/commands.md`](./commands.md) — Telegram bot commands and flags
- [`docs/configuration.md`](./configuration.md) — Environment variables, persistence, and RAM tuning
- [`docs/operations.md`](./operations.md) — Docker, Railway, dashboard usage, and troubleshooting
- [`docs/openapi.yaml`](./openapi.yaml) — Control Center OpenAPI 3.1 specification
- [`docs/research/av1-evidence-map.md`](./research/av1-evidence-map.md) — Experimental report-only AV1 measurements
- [`SECURITY.md`](../SECURITY.md) & [`CONTRIBUTING.md`](../CONTRIBUTING.md) — Vulnerability disclosure and contributor workflow
