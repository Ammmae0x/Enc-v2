# Offline parity follow-up

Release remains blocked. The ledger still has offline gaps in dashboard, media, Telegram and operations. The recorded base for V2 is `6d5b82a5`. Wave 7 commit `2ee55f64` was absent from the local object store and local `origin/main` was still at the baseline. The Wave 7 extraction files and tests remain a sync item.

## Verified changes

- Drain and dedup use the bounded dashboard admission channel and the existing durable queue writer. The rehearsal verified authentication, CSRF rejection, duplicate removal, unchanged generation on a no-op, drain state and Mongo-only recovery. The integrated rehearsal explicitly enables those two HTTP writes. The standalone dashboard has no durable writer.
- Host circuit reset updates the native breaker. Tests exercised an open circuit, validation, RBAC and CSRF. Host health telemetry has additional parity gaps.
- Full queue projections stay cached through TTL expiration and paged cache churn, within the shared 4 MiB budget. Revision changes discard stale bytes. The test verifies that owner and viewer receive the same unfiltered projection allocation.
- Clear HLS masters select one bounded variant and use the pinned HTTP broker for every request. Synthetic transfers exercised HTTP ranges, direct HLS and master HLS. Insecure destinations, protected masters and separate renditions are rejected. Full intake, studio and legacy TurboViPlay parity remain open.
- Telegram transport has album and download requests behind file admission. The deterministic RPC harness invokes the V3 album and download helpers. It observed a cover and thumbnail, DC migration, FloodWait, file-reference refresh at a nonzero offset, full digest match and SQLite reopen. The live service, delivery orchestration and remaining command and button effects are open.

## Coverage

All 6,097 ADR obligations remain in [the regenerated ledger](../milestone7/coverage.json). Three HTTP paths now have specific offline verification. Forty-four of the original 47 501 rows remain unimplemented. The standalone dashboard scan observed 46 responses with status 501 because drain and dedup run on the separate durable entry point. The other 6,050 rows retain their prior evidence classifications. This ledger records fixture coverage and remaining implementation work.

## Development-host measurements

V2 values are from ADR 001. The V3 RSS, startup and eight-client results come from the disconnected release daemon on a shared two-CPU, 8 GiB cgroup with a disposable MongoDB replica. The dashboard rows use the standalone replay fixture. Both V3 runs used the Workstream A build. The later Telegram and HLS paths were verified separately.

|Metric|V2|V3|
|---|---:|---:|
|Idle RSS, MiB|78.13|22.88 median|
|Startup, ms|1,442 median|181.07 median|
|Full dashboard p95, ms|55.520|1.389|
|Conditional dashboard p95, ms|60.610|0.255|
|50-row dashboard p95, ms|6.912|0.205|
|Eight-client full queue p95, identity, ms|Unavailable|42.810|
|Eight-client full queue p95, gzip, ms|Unavailable|7.090|

The eight-client identity target remains unmet after pre-serialization. An earlier run concurrent with builds measured 50.20 ms identity and 33.71 ms gzip. Raw evidence is in bench.json, bench-contended.json and polls.json.

## Checks

The combined gate passed 23 Rust tests and 270 focused V2 tests, rustfmt, strict Clippy, Ruff and Node dashboard checks. This includes the 576 planned V2 launch cases. The storage oracle repeated 290 comparisons. All four Mongo commit boundaries passed against the local replica. The Telegram wire fixture passed with 32 MiB plus 17 bytes. See gate.txt, differential.json, crashes.txt and telegram-rpc.txt.

Reproduce with the private pinned-V2 test environment and disposable MongoDB from the [storage report](../milestone2/REPORT.md).

```sh
export CARGO_TARGET_DIR="$PWD/milestone2/target"
cargo build --manifest-path v3/Cargo.toml --locked --release --bins
python parity/dashboard_writes.py
python milestone6/offline.py
python milestone2/verify.py
./milestone2/oracle.sh
python milestone7/ledger.py --check
python milestone7/bench.py --processes --out /tmp/enc-parity-bench.json
```

## External verification

Telegram remains `PENDING_LIVE_VERIFICATION`. Use previously described isolated test-bot bindings only. This probe sends a synthetic two-item album to the authorized private chat.

```sh
ENC_TEST_ALLOW_SEND=synthetic-album-only cargo run --manifest-path milestone1/Cargo.toml --release --locked --bin enc-transport-probe -- live
```

Fedora 42 remains `ENV_BLOCKED` from the previous mirror attempts. Build on a host with available mirrors.

```sh
./milestone7/build.sh
docker image inspect enc-v3:qualification --format '{{.Size}}'
```

A systemd host with a writable user cgroup can run a constrained, disconnected 24-hour rehearsal. Start the disposable fixture database outside the application scope and build the release daemon first. The NDJSON log keeps the sampler's memory bounded. Complete Railway qualification also requires the full integrated workload.

```sh
systemd-run --user --scope -p MemoryMax=1000000000 -p MemorySwapMax=0 -p CPUQuota=200% \
  python milestone6/soak.py --seconds 86400 --sample-log /tmp/enc-24h.ndjson --out /tmp/enc-24h.json
```
