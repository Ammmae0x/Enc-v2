# Changelog

All notable engineering milestones shipped on `main` are summarized here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/). Enc-v2 tracks the active version in [`version.txt`](./version.txt) (currently `v2.4.3-beta`); formal GitHub release tags are not yet published.

## [Unreleased]

### Added

- **Open-source community health & architecture documentation:** Added `SECURITY.md`, `CONTRIBUTING.md`, `CODE_OF_CONDUCT.md`, `CHANGELOG.md`, `docs/ARCHITECTURE.md`, GitHub issue/PR templates, and an upgraded `README.md` with badges, Mermaid pipeline diagram, engineering highlights, and documentation map. Archived historical root documents (`AUDIT_REPORT.md`, `IMPLEMENTATION_PLAN.md`) under `docs/archive/`.
- **Guarded, report-only AV1 adaptive preview pipeline:** Added bounded per-source AV1 preview scouting (`bot/utils/av1_adaptive_preview.py`, `bot/utils/av1_lossless_stage.py`, `bot/utils/av1_full_scout.py`, `bot/utils/av1_shared_scout.py`), guarded native 720p BT.709 quality-first AV1 preview trials (`#1113`, `#1115`, `#1117`), and empirical measurement reports indexed in [`docs/research/av1-evidence-map.md`](./docs/research/av1-evidence-map.md).
- **Operations Control Center & Telegram Mini App:** Shipped the modular 18-module vanilla ES JavaScript dashboard (`bot/web/js/`) with strict zero-`innerHTML` CSP DOM builders, SSE coalesced live overview, mobile queue cards, History playback and Storyboard strips, Live/Compare frame views, Preset Composer, RSS/Workflows, optional RBAC API keys, Timeline/Wrapped reports, and HMAC-SHA256-verified Telegram Mini App launch (`/dashboard`).
- **Media Expansion Waves (Waves 3–11):** Expanded pure-stdlib `bot/utils/media_registry.py` and `bot/utils/media_naming.py` to 7,118 extractor domains across Tier 1–5 registries (including 31 Bunkr mirrors, 11 PeerTube instances, 98 Owncast instances, 924 mirror mappings, and 116 referer policies), shared cleanly with the isolated `python3 -I` `bot/utils/ytdlp_worker.py` subprocess.
- **50,000-job durable persistence:** Implemented `zlib`-compressed, 4 MiB chunked, SHA-256 checksummed MongoDB manifests (`bot/utils/mongo_blob.py`) alongside serialized single-connection SQLite WAL (`PRAGMA journal_mode=WAL`, `synchronous=NORMAL`, `busy_timeout=5000`) with strict legacy pickle allowlisting (`SnapshotReader` in `bot/utils/sqlite_state.py`).

### Changed

- **December 2026 — 50k-queue performance bounds (`#1071`):** Bounded dashboard queue views, admission checks, scheduler work, prefetch cache handling, and media naming hot paths at 50,000 queue entries, backed by `tests/test_50k_perf_audit.py`.
- **December 2026 — MongoDB root-revision write settlement (`#1065`):** Settled MongoDB queue writes against the observed `_enc_queue_revision` root revision to prevent stale overwrites, and tightened chunked blob ownership and generation pruning in `bot/utils/mongo_blob.py`.
- **December 2026 — Delivery receipts & owner reconciliation (`#1067`):** Preserved per-destination Telegram and TurboViPlay delivery acknowledgements across failures and shutdown, restored split-upload reply chaining, and added owner reconciliation endpoints in `docs/openapi.yaml`.

### Fixed

- **December 2026 — Media input & dashboard auth hardening (`#1063`):** Hardened FFmpeg template validation (blocking `-pre`, `-pass`, additional multi-output muxers, file-accessing filter keys, and codec params such as `csv`/`stats`/`analysis-save`/`qpfile`), tightened dashboard authentication and origin checks, moved `/api/presets/save` to admin RBAC, and moved thumbnail writes off the event loop.
- **December 2026 — Telegram Mini App & dashboard workflow fixes (`#1069`):** Resolved state synchronization, navigation, queue control, and SSE refresh issues across the dashboard and Telegram Mini App, backed by `tests/test_dashboard_ux_audit.py` and `tests/dashboard_ux_audit_regression.cjs`.
- **December 2026 — Adaptive AV1, HEVC & HDR hardening:** Hardened AV1 probes and subtitle processing (`#1121`), required known display-color presence and rejected conflicting display-color metadata (`#1091`, `#1112`), pinned the calibrated VMAF model (`#1095`), guarded original-scale banding (`#1099`), and failed closed on impossible full-fidelity/CAMBI metric values (`#1088`, `#1103`, `#1109`).

## Earlier Milestones on `main`

- **Container & resource discipline:** Pinned `Dockerfile` on Fedora 42 with SHA-256-verified FFmpeg 8.1 builds, pre-provisioned opt-in local Whisper/whisper.cpp STT models, cgroup v2 RAM governor and PSI monitoring (`bot/utils/encode_ram_governor.py`), optional tmpfs staging (`bot/utils/encode_staging.py`), and low-memory Railway presets (`hevc720_railway`, `av1_railway720*`).
- **Dual-target upload coordination:** Built `UploadCoordinator` (`bot/workers/uploaders/coordinator.py`) to reuse a single encode across Telegram and TurboViPlay with failure isolation, bounded streaming RAM, and per-destination receipts.
- **7-shard CI pipeline:** Split the 753-file test suite across 7 parallel GitHub Actions shards (`scripts/ci_parallel_shard.py`) alongside Ruff linting, isolated `bot/web` and lifecycle linting, strict `ResourceWarning` checks, and `node --check` validation.
