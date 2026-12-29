# Offline qualification after Wave 9

**Release blocked.** The [ledger](../milestone7/coverage.json) retains 6,097 original ADR rows. The [handler inventory](OPEN_ITEMS.md) identifies each remaining open button, filter-only callback, partial effect and HTTP classification. Counts measure code coverage by inspection unless a test is named. They do not certify equivalent V2 behavior.

| Surface | At d5e64954 | Current evidence |
| --- | --- | --- |
| Standalone routes | 0 owner 501 | 0 owner 501 in 154 method/path observations |
| Known alternate 501 requests | 2 | 0 in both durable cases |
| Verified HTTP input paths | 7 | 9, plus 40 partial and 105 route-only |
| Command aliases with partial effects | 43 | 106 of 106 |
| Callbacks with partial effects | 12 | 37 of 42 |
| Button expressions with partial effects | 36 | 144 of 174 |
| Generated host policies | 3,774 | 5,639 |

## Evidence and limits

- The fetch returned d34b33aa, including a3b9a702 plus #885. The three requested Python modules and Wave 8a/9 tests match the fetched tree. The original 3,073 frozen domain rows remain separate from the expanded policy count. The registry and adapter tests do not exercise thousands of live hosts. See [generated policies](../milestone4/policies.json).
- [Railway guards](../v3/src/railway.rs) and [launch construction](../v3/src/encode.rs) cover typed 720p AV1 presets, guarded optional probes, portrait/native UHD, decoder budgets and last-moment admission. The scheduler avoids empty timing lookups. Focused tests cover decoder and memory boundaries. Full V2 parity of content analysis, adjusted CRF selection, admission and Smart Hybrid timing behavior has not been demonstrated.
- The [route scan](authorization-continuous.json) is unchanged from the prior baseline. It includes 21 owner 503s and 36 entries without an owner result. The [durable smoke](continuous_http.py) used disposable SQLite and a local single-member Mongo replica. It exercised malformed and accepted torrent uploads, failed-claim retry with review, review reuse rejection, backup merge, queue configuration, owner command changes, stale job rejection, and rehydration of six jobs. Torrent admission computes a tracker-free magnet from the original info bytes. Peer transfer is not exercised. No full durable 154-route differential was performed. The [existing HTTP limitations](CONTINUATION.md) still apply outside the tested branches.
- [Lifecycle](../v3/src/lifecycle.rs) runs a private FFmpeg preview and apply test with a mock file transport. The [daemon](../v3/src/bin/daemon.rs) automatically settles a started render and hands configured outputs to the coordinator. The Turbo tests exercise HTTP multipart, independent receipts, cancellation and reconciliation components. The daemon remains a disconnected rehearsal requiring an explicit input workspace and launch. A fully automatic live queue consumer, complete Studio interactions and all failure and restart permutations across both delivery targets remain unverified.
- [Command dispatch](../v3/src/bot_effects.rs), [canonical actions](../v3/src/bot_actions.rs), [preferences](../v3/src/bot_preferences.rs), [media](../v3/src/bot_media.rs) and [buttons](../v3/src/bot_buttons.rs) share durable state. Filter tests exercise variants. The smoke exercises selected effects including watermark, mux, encoder, caption, window and spoiler settings. The five remaining filter-only registrations are download_button_callback, cancel_turn_callback, estimator_callback, retry_job_callback and overflow_callback_router. Thirty open expressions are listed by file and line in the inventory. V2 token creation, markup, permission and effect parity across every handler has not been established. Some settings only persist preferences. The forwarding peer requires configuration. Update reports the upstream revision and never installs code. Restart requests supervisor handling after draining and checkpointing. Custom FFmpeg accepts only typed arguments.
- Across the entire ledger 714 rows are OPEN, including 30 button expressions. Five more are FILTER_ONLY. Inventory, policy, loaded, fixture, asset, route and partial classifications are not acceptance results. The prior performance numbers were not remeasured.

## Verification

All three workspaces passed rustfmt and strict all-target Clippy. SHA-1 output formatting and constant slice chunking were corrected during the gate. The locked test run passed 60 V3, 9 enc-state and 4 transport tests. Ruff passed. Wave 8a and 9 passed 34 tests. No Docker build, production access, benchmark or crash campaign was attempted.

Reproduce with the pinned Rust toolchain, FFmpeg and disposable Mongo replica on loopback port 27862. Use a fresh temporary pytest base directory.

```sh
for m in milestone1 milestone2 v3; do
  cargo fmt --manifest-path "$m/Cargo.toml" --check
  cargo clippy --manifest-path "$m/Cargo.toml" --locked --all-targets -- -D warnings
  profile=""
  if [ "$m" = milestone1 ]; then profile=--release; fi
  cargo test --manifest-path "$m/Cargo.toml" --workspace --locked $profile
done
ruff check .
python -m pytest -q --basetemp="$(mktemp -d)/wave" tests/test_media_expansion_wave8a.py tests/test_media_expansion_wave9.py
CARGO_TARGET_DIR="$PWD/milestone2/target" cargo build --locked --manifest-path v3/Cargo.toml --bins
python parity/continuous_http.py --out parity/authorization-continuous.json
python milestone7/ledger.py --check
```

The external gates remain PENDING_LIVE_VERIFICATION for isolated Telegram, ENV_BLOCKED for the prior Fedora build, and open for a matched 1 GiB 24-hour soak. Keep V2 authoritative.
