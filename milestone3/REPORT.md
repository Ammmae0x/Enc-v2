# M3 · Dashboard replay checkpoint

**Partial.** The Axum loopback harness embeds the original static assets and applies a generated V2 route and permission table covering 154 method/path pairs. [Authorization observations](authorization.json) list responses by role. A route entry alone does not establish feature parity. There are 38 non-HEAD operations returning 501 for the owner probe, including external media, intake, backup, operational controls and workflow actions. Several catalog endpoints implement only a subset. Catalog and queue changes are local replay state and are not a production durability path. Do not expose the replay binary. Its OTP approval and Mini App token are synthetic.

The [V2 middleware run](v2_denials.json) and Rust replay checked 120 anonymous API denials and 66 missing-header denials. Origin and Referer disagreement, role restrictions, OTP consumption, session issuance, signed and duplicate-field Telegram initData, CSP and an eight-listener SSE limit were exercised. Audit retains at most 1,024 route digests and statuses. The replay rate budget is process-wide. Persistent authentication, per-actor budgets, role changes on active streams, exact audit fields and complete successful response diffs are open.

[Raw debug measurements](polls.json) use the same synthetic 2,500-job dataset as ADR 001 and loopback keepalive through the last byte. After three warmups, 100 calls per case gave full p95 3.780 ms, full conditional 0.784 ms and pages 30/50/250 at 0.621/0.707/1.005 ms. Four snapshot hashes matched V2 exactly. Full invalidation took 116.585 ms in this run. The 4 MiB/256-entry, 30-second LRU caches immutable response bytes by role, revision and query. The fixture retains decoded rows and serializes misses under a lock. Changed projections, large queues and concurrent clients need further work.

Run from the checkout root with the V2 test environment. The gate passed three Rust tests, 16 V2 tests, strict Clippy, rustfmt, Ruff, JS syntax and 15 dashboard regression scripts.

```bash
./milestone2/oracle.sh ../milestone3/contracts.py
./milestone2/oracle.sh ../milestone3/anonymous.py
(cd v3 && cargo fmt && CARGO_TARGET_DIR=../milestone2/target cargo build --locked)
PROFILE=debug python milestone3/replay.py
v3/gate.sh v3 tests/test_dashboard_queue_conditional.py tests/test_web_security_hardening.py tests/test_milestone4_workflows_rbac.py
```
