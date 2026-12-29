# Offline parity implementation follow-up

The 154-route standalone scan returned five owner responses with status 501, down from 46. Drain and dedup were already verified through the durable daemon and still require its queue writer. Of the 44 previously unimplemented method/path combinations, 41 moved out of blanket 501 handling, with some paths limited to validation or an explicitly configured backend and three remain entirely unimplemented. A response status alone does not establish full V2 parity. The release remains blocked on offline work as well as the external gates.

## Verified on the branch

- Studio planning validates FFmpeg options and assembles deinterlace, tonemap, denoise, scaling, loudness, dialogue downmix, language tags and subtitle codec/disposition arguments. Tests cover graph injection and bitmap subtitle handling. The media launcher applies typed filters and can materialize validated soft or burned subtitle uploads in a private workspace.
- TurboViPlay discovery and upload use pinned HTTPS and preserve structured legacy provider receipts. The loopback test checks discovery credentials, streaming multipart fields, folder ID, result metadata and retry delay. Per-target receipts reject changed destinations. Existing unbound, ID-only receipts require reconciliation.
- The durable HTTP smoke confirmed review and single-use confirmation, queue backup and merge restore, Telegram permit and queue pause through the private replay input, and recovery from MongoDB after reopening SQLite.
- Process tests cover pause, resume, reaping after cancellation and rejecting a stale attempt ID. Preview and completed comparison use bounded FFmpeg reads. Telegram range parsing and stale-reference retry share the native transport. Historical HTTP streaming requires a configured Telegram transport.
- Adaptive recommendations, workflow dry-runs, Wrapped statistics and image, storyboard fallbacks, host health, audit-preserving log clearing, notification tests and bounded URL inspection use real calculation, storage or transport paths.

## Specific open HTTP work

| Method and path | Remaining work |
|---|---|
| POST /api/ops/cleanup | Managed workspace ownership, minimum-age cleanup and accounting |
| POST /api/ops/tracemalloc | Native allocation tracing and compatible control/snapshot semantics |
| POST /api/settings/nsfw-test | Run and report the synthetic classifier probe |
| POST /api/queue/drain, /api/queue/dedup | Attach the durable writer in the standalone configuration. Existing daemon path verified. |
| POST /api/queue/enqueue, /api/queue/enqueue_bulk, /api/queue/probe_url | Full extractor and collection semantics, bulk modes, history dedup, recommendation and status parity |
| POST /api/queue/bulk | Transient retry, all scheduler policies and full review/response compatibility |
| POST /api/quarantine/replay, /api/quarantine/replay_all, /api/quarantine/clear, /api/quarantine/clear_all | Legacy identities, failure-record compatibility, replay filters and batch behavior |
| GET/HEAD /api/backup/download, POST /api/backup/restore | Full portable payload coverage. The queue-only importer rejects unsupported sections. |
| POST /api/queue/upload_aux | Torrent admission and full integration from durable attachment to scheduled encode |
| GET/HEAD /api/encode/preview, /api/encode/compare | Continuous worker registration, live pair alignment, throttling and cache parity |
| POST /api/encode/pause, /api/encode/resume, /api/encode/cancel | Full queue ownership integration and durable cancel/requeue behavior |
| GET/HEAD /api/media/{kind:stream\|thumb}/{history_id} | Compatible alternate selection, session revocation during stream and full replay |
| GET/HEAD /api/history/storyboard/{history_id} | Measured frame sampling and retained image cache |
| GET/HEAD /api/adaptive, POST /api/adaptive/decide | Complete legacy calibration normalization, differential quality tests and UI parity |
| GET/HEAD /api/wrapped, /api/wrapped.png | Display timezone and V2 rendering parity |
| GET/HEAD /api/ops/host_health, POST /api/ops/clear_errors, /api/ops/clear_logs, /api/ops/memory/reclaim | Full worker telemetry, log cursor/schema and backend cache coverage |
| POST /api/webhooks/test, /api/alerts/test, /api/rss/check | Notification outcome/retry parity, Telegram alert dispatch and configured RSS poll execution |
| POST /api/timelines/replay, /api/studio/plan, /api/workflows/dry_run | Legacy timeline normalization, FFmpeg capability fallback and all legacy autorule simulation |

The coverage ledger lists every command alias, callback handler and button template by name. FILTER_ONLY means the effect is still open. EFFECT_PARTIAL means specific behavior exists and other arguments, permissions, integration or response paths remain open. No additional command or callback family is marked complete. Full Studio preview/apply and scheduled job execution, TurboViPlay dual-target end-to-end delivery and cancellation reconciliation, and Telegram update processing remain open.

## Verification

Rustfmt and strict Clippy passed for all three workspaces. The V3 workspace passed 40 tests, the state workspace passed seven, and the transport probe passed four. The probe tests used the existing release build after an unoptimized build was stopped to free disk space. The standalone scan passed its auth and route checks, and the disposable Mongo smoke passed. No benchmarks, V2 pytest suites or crash-boundary campaigns were rerun in this implementation turn.
