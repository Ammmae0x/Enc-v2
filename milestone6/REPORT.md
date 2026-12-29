# Integrated offline checkpoint

**Partial.** The disconnected daemon creates a disposable SQLx WAL and a unique bot namespace on the loopback m2 replica set. The authenticated viewer on loopback reads projections from committed generations. Replay stdin is the only control input. It accepts fixture pause, resume, pause-after, status, add, move, sort, undo, backup and recovery operations. Unsupported commands return an explicit error. Never expose this fixture server or provide a real token.

The pinned Telegram oracle passed 160 V2 tests. The Rust dispatch test matched 106 aliases, 246 variants, 42 callback samples including group 99 and three listener groups. This proves filter selection only. The update classifier is owner-only. Full handlers, callback effects and aliases for long button data, pacing, edit and progress loops, production update consumption and cursor reconciliation remain open.

The transport rejects excess admissions immediately with separate eight-control and two-file limits. Detached operations retain permits through completion after caller cancellation. The file path streams via grammers. SQLite FULL/WAL stores DC options, home DC, peers, self identity and update positions in a private file. In-memory DC count is capped at 64. Peer eviction, aggregate byte accounting and restart after loss of the ephemeral session file remain open.

|Synthetic 32 MiB + 17 B RPC run|Idle KiB|Peak KiB|Upload MiB/s|Download MiB/s|
|---|---:|---:|---:|---:|
|M1 release fixture|3620|11216|93.937|34.697|
|V3 SQLite and admission gate, debug|9464|17040|55.541|7.306|

[Original probe](rpc.txt) and [adapted probe](session_rpc.txt) exercise TL serialization with a fixture sender, migration, FloodWait, album, thumbnail, cover, reference refresh and matching downloaded bytes. The latter wraps the probe as a single admitted operation and reopens migrated DC 4. It does not exercise every Transport::call variant or establish connected throughput.

[Release daemon samples](raw.json) cover a 15-second check with 2,500 initial jobs, 261.21 ms to ready, 23.23 MiB initial RSS, 283 requests, 30.39 MiB sampled high water, Mongo-only recovery of the paused generation into another SQLite database, resume, local backup, enqueue, move, undo and SIGTERM drain with checkpoint. The synthetic dashboard forbids writes and SSE. Poll times include Python JSON parsing. The separate M3 harness exercises writes and SSE.

Legacy TurboViPlay has pinned HTTPS discovery, streamed multipart, folder selection, receipt parsing and retry handling. Upload targets outside turboviplay.com are rejected. The dual coordinator journals each destination separately. Unknown receipts require reconciliation. Cancelling the caller cannot retract a Telegram operation already accepted. Tests cover fixture receipts, cancellation before send and deduplication. Simultaneous successful dual delivery, provider acceptance, all V2 retry rules, Mongo-backed receipt recovery and cancellation mid-transfer remain open. No external upload was attempted. Feed link extraction, bounded alerts and HTTPS webhook primitives lack the full scheduled V2 operations loop.

## Reproduction

Use the disposable replica set setup from milestone2/REPORT.md and the V2 test venv. The RPC build modifies only a temporary copy of grammers-mtsender. The live gate remains mandatory before cutover.

```sh
./milestone1/oracle.sh
python milestone1/replay.py
milestone1/target/release/enc-offline-replay replay
python milestone6/offline.py
CARGO_TARGET_DIR="$PWD/milestone2/target" cargo build --release --locked --manifest-path v3/Cargo.toml --bin daemon
python milestone6/soak.py --seconds 15
v3/gate.sh v3 tests/test_bot_commands.py tests/test_upload_coordinator.py tests/test_turbo_direct.py tests/test_callback_dispatch.py tests/test_telegram_gate.py
```

Gate passed with 16 Rust and 46 focused V2 tests, formatting, strict Clippy, Ruff, dashboard syntax and regression checks.
