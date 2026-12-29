# Offline qualification after upstream 7c25ee6d

**Release blocked.** Keep V2 authoritative. The [ledger](../milestone7/coverage.json) tracks 6,097 obligations from the frozen ADR. The [inventory](OPEN_ITEMS.md) names each handler and every remaining OPEN row. The [gate output](closing-gates.txt) records the selected tests and totals.

| Surface | Before | Current evidence |
| --- | --- | --- |
| Command aliases | 106 partial | 106 partial |
| Callback registrations | 37 partial, 5 filter-only | 42 partial |
| Button expressions | 144 partial, 30 open | 163 partial effects, 11 partial delegates |
| HTTP | Zero 501 responses in standard scan and two durable alternate cases | Same result on this build |
| Runtime defaults | 139 open | 105 round-tripped, 34 open |
| All literal OPEN rows | 714 | 579 offline, zero external |

The 579 comprise 203 environment, build and child-process keys, 145 initialized Config attributes, 34 runtime settings, and 197 module and worker mappings. Some functionality is present but there is no complete per-row differential proof. The other classifications also carry limitations. In particular the dashboard tests cover nine specific input paths, 40 partial paths and 105 route-only entries. The external staging gates are tracked separately from the 6,097 ADR rows.

## What changed

The fetched V2 reference advanced from d34b33aa to 7c25ee6d. The bot and test trees match that source except for the branch's isolated visual worker. The registry remains at 5,639 host policies. The frozen matrix still enumerates the original 3,073. The Rust planner adds typed AV1 fast, UHD8 and low-memory options and revised memory boundaries. This does not prove identical planning for every profile, sample and rate-control mode.

[Interaction code and tests](../v3/src/interactions.rs) exercise the following paths.

- Owner-scoped cancellation uses a bounded transfer registry and per-operation cancellation tokens. The test checks the cancellation signal, authorization and stale handles. The disconnected fixture does not exercise live concurrent update delivery.
- Estimator choices enqueue the source message with a selected preset or discard the estimate. The retry callback consumes an identified transient failure and publishes the modified queue entry and metadata in the same generation. The replay checks CRF adjustment, stream copy, Railway HEVC, stale retries and Mongo-only recovery.
- Oversized panel data is resolved by opaque expiring aliases with a 128-entry bound. A long preset name exercises inspection and deletion through this path. The eleven dynamic delegate expressions represent shared payload forwarding. There is no exhaustive enumeration of their possible values.
- The replay covers track navigation, toggling, saved maps, queue insertion and close. A generated video exercises FFmpeg remux into a fake file transport. The replay also covers A/B preset activation, permanent failure confirmation, confined cleanup, encoder watchdog deferral, attempt-specific cancellation, upload cancellation signaling and queue preset selection.
- The TurboViPlay mock sends both targets, then reopens SQLite after the mock server stops and checks that successful receipts prevent repeat delivery. A different folder is rejected. The Studio fixture renders a preview and a final file. The full V2 job lifecycle, transport markup, policy consumers, and every failure combination remain unqualified.

The [HTTP smoke](continuous_http.py) exercises the standalone method/path inventory and uses a separate local writer for mutation cases. The standalone trace includes 21 owner 503 results and 36 entries without an owner result. Durable torrent admission and a reviewed transient retry both succeeded. All 105 frozen settings were submitted and read back after hydration. Toggle values were varied, other values used the frozen defaults. A mixed invalid patch was rejected. The test verifies persistence and validation, not every downstream setting effect. The [earlier limitations](WAVE9.md) remain applicable outside the tests above.

## Verification

Rustfmt and strict all-target Clippy passed in three workspaces. Rust passed 64 V3 tests including the Mongo-backed test, nine state tests and four transport tests. Ruff and all 34 focused Wave 8a/9 tests passed. No new benchmark or Docker build was run.

To reproduce, use a disposable single-member replica set named `m2` on loopback port 27862, the pinned FFmpeg and the project toolchains. The replay writes randomized test namespaces under `enc_m2_shadow`.

```sh
set -e
for m in v3 milestone2 milestone1; do
  export CARGO_TARGET_DIR="$PWD/milestone2/target"
  if [ "$m" = milestone1 ]; then export CARGO_TARGET_DIR="$PWD/milestone1/target"; fi
  cargo fmt --manifest-path "$m/Cargo.toml" --check
  cargo clippy --offline --locked --manifest-path "$m/Cargo.toml" --all-targets -- -D warnings
  case "$m" in
    v3) cargo test --workspace --locked --offline --manifest-path v3/Cargo.toml -- --include-ignored
        cargo build --locked --offline --manifest-path v3/Cargo.toml --bins ;;
    milestone2) cargo test --workspace --locked --offline --manifest-path milestone2/Cargo.toml ;;
    milestone1) cargo test --workspace --locked --offline --release --manifest-path milestone1/Cargo.toml ;;
  esac
done
ruff check .
python -m pytest -q --basetemp="$(mktemp -d)/wave" tests/test_media_expansion_wave8a.py tests/test_media_expansion_wave9.py
python parity/continuous_http.py --out parity/authorization-continuous.json
python milestone7/ledger.py --check
```

The external gates are an isolated Telegram probe (PENDING_LIVE_VERIFICATION), Fedora 42 image qualification (prior ENV_BLOCKED, skipped this pass) and a 24-hour matched 1 GiB Railway soak. No production credentials or database were used.
