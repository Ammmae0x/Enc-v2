# Enc-v3 Milestone 1 • Transport feasibility

**Original decision — hold.** Offline feasibility was subsequently approved. The deferred live check is a mandatory blocker before Milestone 6. Keep Architecture 1 provisional. The candidate passes offline RPC replay with room under 35 MiB. Connected Telegram RSS, real throughput and server acceptance remain unverified. No isolated bot credentials or authorized test destination were available. No login attempt, external message, migration, deploy or Milestone 2 work took place.

The approved baseline is Enc-v2 main at `6d5b82a5c5aec21a7dee86d798ee24e3dda56111`. Legacy TurboViPlay remains in scope including existing links and dual delivery. The ADR now assigns it to `delivery::turbo`. Only new external delivery is excluded.

## Observed memory and rates

Linux amd64, 2 CPU quota, shared 8 GiB cgroup v2, local release builds with Rust 1.101.0, grammers 0.12.0, Python 3.13.5 and wzgram 3.1.7. No other V3 components were linked. RSS is process-wide VmRSS and lifetime peak is VmHWM from /proc/self/status. Each 32 MiB result is the median of three fresh processes. Each transfer includes an extra 17 bytes to exercise a partial last part.

|Isolated client and workload|Idle MiB|Peak MiB|Upload MiB/s|Download MiB/s|
|---|---:|---:|---:|---:|
|grammers, unmodified disconnected runner, 10 s|2.74|—|—|—|
|grammers, 32 MiB RPC replay|3.47|11.04|87.799|35.391|
|grammers, 1,900 MiB RPC replay, one run|3.42|10.93|124.125|38.838|
|wzgram, 32 MiB mock sessions|39.55|54.24|10.950|21.349|
|Connected test bot, ten-minute idle|Pending|Pending|Pending|Pending|

The large run transferred 1,992,294,417 bytes in each direction in 15.3072 and 48.9210 seconds. All 3,801 parts matched their expected offsets and contents. The streamed output digest matched the original. No full-size buffer was required. The Rust replay sampled idle once per second for three seconds after fixture auth. The Python sample followed three seconds with a disconnected bot client. Both fixture servers were in-process.

**These rates cannot establish a Telegram speedup.** Both simulations add 10 ms per RPC. V2 uses its bot pacing and session pools, 512 KiB upload parts and 1 MiB parallel downloads. Rust uses four unpaced upload workers and sequential 512 KiB download requests. Python reads a warm temporary file and mocks session.invoke. Rust generates the same MP4 stream in memory and includes TL serialization, validation and download recovery. Timers exclude album creation and the injected FloodWait on a separate JPEG. No socket, DC handshake, encryption, Telegram limits or remote congestion is represented. The rates describe different local implementations. Retain coordinated pacing as a parity requirement. Do not extrapolate the RSS delta to the whole daemon or a 1,000 MB Railway container.

## Evidence by requirement

|Contract|Exercised path|What remains open|
|---|---|---|
|Bot identity and DC migration|Real Client::bot_sign_in receives USER_MIGRATE_4 from DC 2, reissues on 4 and checks the bot and authorization state. Invalid credentials stop on one 401 in a separate test|Live handshake, login, update and session behavior|
|Secondary DC|FILE_MIGRATE_5 during download. Independent AUTH_KEY_UNREGISTERED scenario checks export from home, import on destination and successful retry|Actual cross-DC network, CDN and connection recovery|
|FloodWait|Real sender retry policy receives FLOOD_WAIT_1 and the mock rejects an early retry. One retry allowed up to 5 s, longer/repeated waits propagate. No blind I/O retries|Shared V2 account/method coordination, pacing and real quotas. Never deliberately provoke flooding|
|Reference expiry|After one part the fixture expires its reference. The adapter refetches the same peer and message, verifies document ID and size, then restarts the iterator at the next part once. Changed-document test rejects substitution|Real stale messages, differing peer types and legacy file-ID resolution|
|Large files|Client::upload_stream, SaveBigFilePart, four workers, short final part, iter_download, strict length and SHA-256. Both fixture sizes pass|Real sustained limits, loss, server-side transformations, CPU and data-center rate|
|Album and cover|InputVideo with JPEG thumbnail and separate uploaded cover. Check the serialized final album cover, reversed fixture update order, two distinct message IDs, same peer/group, thumbnail and returned cover|Actual server persistence, image choice, permissions, client presentation|
|Reconnect, edits, cancellation|Restart sender with same MemorySession, check migrated home DC and a typed edit. Cancel an in-flight read, then reuse the pool|Actual TCP reconnect, updates gap recovery, ambiguous sends and cancellation of live transfers|
|RSS|Stock disconnected and offline fixture processes passed the local 35 MiB check|Ten minutes of connected idle and post-transfer recovery in the target environment|

### Findings that affect the decision

1. In grammers-client 0.12.0, client/messages.rs converts uploaded album items via upload_media. media/media.rs Document::to_raw_input_media resets video_cover to None. The probe uploads the document first, restores the cover on its raw input reference, and then uses send_album. It rejects missing receipts and media. The fixture checks both stages. A Telegram-generated thumbnail could differ from the submitted image.
2. The library's DownloadIter handles migration and auth export but needs application-level expired-reference recovery. A new iterator is required after an error. Timeout and integrity checks bound this probe. Repeated redirect and auth loops deserve additional transport hardening.
3. SenderPoolHandle and per-connection requests in grammers-mtsender use unbounded channels. This probe has one producer and a bounded transfer workload. Meeting the future no-unbounded-collections rule requires a bounded sender design or reviewed upstream changes. MemorySession is disposable and inappropriate for retaining production peer state.
4. No production billing, network, session or legacy file ID is touched. An in-memory reconnect preserves state only within a process. Public-only media constraints remain unchanged. No source URLs or third-party uploads are involved.

## Contract capture and checks

[contracts.json](contracts.json) freezes 106 command names and aliases with 246 accepted prefix, suffix and bot-mention inputs, 42 callback filters including fallback, and three incoming media types across two listener groups. [contracts.py](contracts.py) evaluates V2's registered wzgram filters and malformed variants in an isolated git archive, checks callback overflow round-trip and compares the snapshot. Dispatch names are derived from source. It never invokes destructive commands. This records routes and selected behaviors, not full business-level V3 parity.

The [160 passing V2 tests](results/v2-tests.txt) include auth, callback ownership, edits, upload safety, cancellation, coordinator and TurboViPlay tests. The [10 passing Rust tests](results/rust-tests.txt) include [RPC replay](src/replay.rs) and four tests also run in the stock build. Release Clippy with warnings denied, Rust formatting and Ruff passed. The [raw results](results/) and [summary checker](summarize.py) are included. A fixture success string such as bot_authorized=true applies only to its labeled mode. The table uses final-*.txt, idle.txt and wzgram-*.txt. The earlier replay-*.txt and large.txt capture the run before the additional authorization check after idle. The earlier 32 MiB upload median was 122.437 MiB/s, showing substantial local timing variability. The final stripped stock executable was 3,953,120 bytes.

## Reproduction

Use this directory in the isolated worktree. The oracle requires the pinned V2 Git object and a Python environment with V2 requirements and pytest. Cargo.lock pins the Rust dependency graph. No live credentials are required for these commands.

```sh
bash oracle.sh
ruff check .
cargo fmt --check
rustfmt --edition 2024 --check fixture_runner.rs
cargo clippy --release --locked --all-targets -- -D warnings
cargo test --release --locked
cargo build --release --locked
target/release/enc-transport-probe idle
python replay.py clippy
python replay.py test
python replay.py build
target/release/enc-offline-replay replay
target/release/enc-offline-replay large
env -i PATH="$PATH" HOME="$PWD" python wzgram_probe.py
python summarize.py
```

The replay builder copies the exact locked sender into a disposable target directory and appends [one test runner](fixture_runner.rs). It enables deserialization of request types and intercepts invocations before networking. Every other sender request, including CheckRetry, goes through grammers. The stock executable uses the original crate and has no fixture entry point. The MP4 and JPEG are locally generated FFmpeg testsrc2 patterns with silent audio in the MP4. A trailing MP4 free box produces deterministic transfer sizes.

## Live gate

Only after explicit authorization, use a dedicated test bot, a positive private user ID which has already started the bot, and secret environment bindings ENC_TEST_API_ID, ENC_TEST_API_HASH, ENC_TEST_BOT_TOKEN and ENC_TEST_CHAT_ID. No production session or token is appropriate. The stock executable refuses sending unless ENC_TEST_ALLOW_SEND is exactly `synthetic-album-only` and its argument is `live`. It keeps an in-memory session, signs in, samples 600 seconds of idle RSS, rechecks authorization, uploads synthetic media, sends one two-item album to that chat, verifies the returned media and downloaded bytes, and attempts logout. The album remains in that chat. The global run deadline is 20 minutes plus cleanup. The probe never accepts arbitrary upload paths or URLs.

A successful live smoke run alone would not prove a rare migration or genuine expired-reference event. Review sanitized evidence for those cases and real near-limit transfers under separately authorized conditions. Measure post-transfer recovery and repeat with matched pacing, CPU and cgroup limits. Keep the gate closed if any mandatory case lacks evidence, if any capability regresses, or if connected idle exceeds 35 MiB. Milestone 2 was subsequently authorized independently of this deferred live gate.
