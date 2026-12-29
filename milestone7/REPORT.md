# Enc-v3 qualification decision

The original qualification measurements below are retained as a baseline. The [latest offline parity run](../parity/FINAL_PASS.md) records the subsequent changes and open obligations.

**BLOCKED. Keep V2 authoritative.** The branch contains offline checkpoints for M3 through M7. Successful fixtures do not establish feature parity. No production credential, account, session, database, push, merge or deployment was used. The qualification image defaults to the disconnected rehearsal. Do not route traffic to it.

## Results on one Linux amd64 host

The test environment had a two-CPU quota and an 8 GiB cgroup. The 1,000,000,000-byte test and connected idle remain open. V2 observations are from [ADR 001 §1](../ARCHITECTURE_V3.md). V3 used Rust 1.101.0, a local disposable MongoDB 8.0.40 single-member replica, ephemeral SQLite and a disconnected grammers sender. The 21.29 MiB release daemon accepts test stdin and only serves authenticated read operations on loopback. It lacks the full production workload. Rates across different fixtures cannot establish a speedup.

|Measure|V2|V3 observation|Scope|
|---|---:|---:|---|
|Disconnected RSS|78.13 MiB|22.87 MiB median, 23.29 max|V3 measured immediately at readiness with 2,500 generated jobs across 30 launches|
|Local launch|1,442 ms median|168.58 ms median, 408.76 p95, 512.74 max|Process to fixture import, sender creation and bind. Warm filesystem. At least one launch exceeded 500 ms|
|Full queue p95|55.520 ms|0.588 ms|Same dashboard fixture, one client, 100 hot requests|
|Full conditional p95|60.610 ms|0.210 ms|Same fixture|
|Page 50 p95|6.912 ms|0.308 ms|Same fixture|
|Page 50 conditional p95|7.878 ms|0.195 ms|Same fixture|
|Daemon RSS during download|85.79 MiB|Open|No matched integrated transfer|
|HTTP throughput|192.58 MiB/s|76.85 MiB/s ranges, 85.36 MiB/s HLS|V3 synthetic 8 MiB assembly with injected delay, no WAN|
|Daemon RSS during x265|82.01 MiB|Open|V3 standalone media process peaked at 2,160 KiB sampled, FFmpeg at 93,788 KiB, different clip|
|Upload daemon RSS|94.04 MiB|Open|V3 SQLite RPC fixture peaked at 17,040 KiB in isolation|
|Upload/download RPC|39.55/21.35 MiB/s|55.54/7.31 MiB/s|M1 wzgram vs M6 debug SQLite replay, different pacing and part sizes|
|Image size|Unavailable|ENV_BLOCKED|Neither full image measured|

[Dashboard samples](polls-final.json) include a 4.52 ms full rebuild after invalidation. The V2-equivalent fixture and integrated queue have different data. [Integrated samples](bench.json) use 1,000 requests per cell through the last byte, without concurrent writes. Timing excludes client decoding. The script verifies identical bytes or unchanged tokens. Each client is a Python thread. [Independent processes](processes.json) repeat with separate interpreters.

|Integrated queue p95 ms|1 plain|8 plain|1 gzip|8 gzip|
|---|---:|---:|---:|---:|
|Full|2.089|29.909|0.290|3.941|
|Full conditional|0.281|2.574|0.166|6.381|
|50 rows|0.179|4.802|0.211|2.697|
|50 conditional|0.197|3.323|0.170|3.129|

**The concurrent full plain transfer fails the 10 ms requirement.** Initial measurements were [15.90 ms](before-compression.json). With separate client processes the final full plain result was 33.70 ms versus 2.26 ms with gzip. The cache now accounts for compressed representations under the same byte cap. Conditional tokens and decompressed bytes match. Timings vary with CPU contention. This is not a matched interleaved Railway comparison.

[Final two-minute soak](soak-final.json) completed 2,047 polls with control mutations, 30.01 MiB sampled high water, 27.25 MiB last RSS, backup, Mongo-only recovery and clean SIGTERM drain. [Earlier run](soak.json) completed 2,229. These runs cannot establish 24-hour stability or overlapping transfer and encode behavior. [FFmpeg samples](media.json) contain 1,000 governor ticks per codec and approximately 5 ms process sampling. Maximum tick p99 was 0.2714 ms. Live PSI was unavailable.

## Coverage and evidence

[coverage.json](coverage.json) accounts for 6,097 inventory obligations. The generator checks section counts, the source digest, dispatch keys, endpoint identities, local extractor membership and effective V2 root policies. One module row retains its complete helper list. The labels describe available evidence. No inventory row receives a blanket parity pass.

* [M2.5](../milestone2.5/REPORT.md) reuses immutable non-queue references. [Crash rerun](crashes.txt) recovered generations 1/1/1/2 at the four boundaries with zero lost acknowledged changes and no phantom rows. The fourth CAS was already durable before acknowledgement. [290 differential checks](migration.json) include V2 shadow import, reverse export, restored order and bytes, all 18 logical stores, deletion markers, permission mapping and forbidden pickle rejection. No real user data was migrated.
* [M3](../milestone3/REPORT.md) reproduced the 154 route authorization observations and all 29 [original assets](assets.json). 47 method/path combinations including nine HEADs returned 501 for the owner probe. 107 have route-level evidence only. Eleven views remain partial. Persistent authentication, full endpoint effects and Mini App workflows are open.
* [M4](../milestone4/REPORT.md) loaded 18 adapters and [denied direct file and socket access](worker.json). 3,073 policy entries and 1,755 upstream inventory entries do not prove site extraction. Clear finite HLS only, no challenge resolution. Verify public fixtures per adapter and exercise the complete broker chain.
* [M5](../milestone5/REPORT.md) passed 576 plan comparisons and three synthetic media recipes. Remaining studio, quality, subtitle, crop, gallery and resource scheduling paths need differential tests.
* [M6](../milestone6/REPORT.md) covers 148 filter registrations and three media listener groups. Production update consumption, full command and callback effects, transfer coordination, durable receipt recovery, operations schedules and integration of intake through delivery remain open. Keep legacy TurboViPlay. No new storage provider or remote worker was added.
* 858 button, configuration and module obligations have no row-level acceptance. The 51 storage obligations are labelled fixture scope only. The permanent exclusions still apply.
* [Gate log](gate.txt) covers rustfmt, strict Clippy, 19 Rust tests, Ruff, browser script syntax and Node regressions, and 281 pinned V2 tests. Additional M1 replay and V2 suites are documented in M6. The two new integration tests exercise protected playlists, mirror confusion and a child plus grandchild ignoring SIGTERM. Source checks found no prohibited DOM or dynamic-code sinks in the unchanged assets. These tests do not constitute a complete security audit.

## Reproduce locally

Use the pinned V2 Git object and test venv, libseccomp, Node, pinned FFmpeg and ffprobe, psutil and Rust 1.101.0. Start only the disposable replica described in [M2](../milestone2/REPORT.md) on 127.0.0.1 port 27862. Run from the checkout root. Benchmarks write fresh evidence files.

```sh
export CARGO_TARGET_DIR="$PWD/milestone2/target"
cargo build --manifest-path milestone2/Cargo.toml --locked --release
cargo build --manifest-path v3/Cargo.toml --locked --release --bins
python milestone2/verify.py
./milestone2/oracle.sh
./milestone1/oracle.sh
python milestone6/offline.py
python milestone5/bench.py --release
python milestone7/bench.py
python milestone7/bench.py --processes
python milestone6/soak.py --seconds 120 --out milestone7/soak-final.json
python milestone7/verify.py
python milestone7/ledger.py --check
v3/gate.sh v3 tests/test_audit_phase3_security.py tests/test_stage3_parsing_security.py tests/test_web_security_hardening.py tests/test_sqlite_state.py tests/test_dashboard_queue_conditional.py tests/test_ram_budget_and_governor.py tests/test_turbo_direct.py tests/test_bot_commands.py tests/test_upload_coordinator.py tests/test_media_subprocess_wait_cleanup.py
```

## Remaining external gates

**ENV_BLOCKED** for Fedora 42. Both [default](docker.log) and [host-network](docker-host.log) builds loaded the pinned base and failed resolving DNF mirror metadata. A host HTTPS probe returned CONNECT 403. The manifest verifier checks base digests, checksums, FFmpeg arguments, non-root execution and the build script. Compiler, Rust lock, FFmpeg and yt-dlp wheel are pinned. RPM versions remain mirror-dependent. Image build, runtime validation and layer sizes are unverified. On a host with working Fedora 42 mirrors run the following local-only checks.

```sh
./milestone7/build.sh
docker image inspect enc-v3:qualification --format '{{.Size}}'
docker run --rm --network none --entrypoint ffmpeg enc-v3:qualification -version
docker run --rm --network none --entrypoint python3 enc-v3:qualification -I -c 'import yt_dlp.version as v; print(v.__version__)'
```

**PENDING_LIVE_VERIFICATION** for Telegram. Only use an isolated bot and consenting private test user who already started it. Bind ENC_TEST_API_ID, ENC_TEST_API_HASH, ENC_TEST_BOT_TOKEN and positive ENC_TEST_CHAT_ID privately. The following command sends a two-item synthetic album that remains in the chat, checks the download and attempts logout. Never use production bindings.

```sh
ENC_TEST_ALLOW_SEND=synthetic-album-only cargo run --manifest-path milestone1/Cargo.toml --release --locked --bin enc-transport-probe -- live
```

The live probe is the isolated M1 transport. It does not qualify the integrated SQLite transport, near-limit transfers or full daemon. Require connected idle ≤35 MiB, verified migration and reference renewal, full parity, 24 h soak, matched 1,000,000,000-byte cgroup and the remaining ADR gates before cutover. No merge or deployment is authorized.
