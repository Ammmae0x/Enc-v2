# Milestone 2.5 · Collection reuse

Each part now carries its own epoch. Older manifests inherit the head epoch. Incremental queue changes write only the queue stream. An explicit full replacement compares both directions of SQLite EXCEPT for non-queue streams so prior chunks are reused only for identical rows. The sweeper protects each collection's referenced epoch. Control changes remain manifest-only.

The disposable MongoDB 8.0.40 replica set passed all four SIGABRT boundaries. Recovery yielded generations 1, 1, 1 and 2 with zero lost acknowledged mutations and zero phantom rows. Repeated queue moves, stale CAS and reimport retained generation 1 users, code, filter and RSS. Deleting a referenced RSS chunk caused hydration to reject the snapshot and fence writes. Legacy and new manifests are readable by the new binary. Use the new binary for reverse export because older readers lack per-part references.

[Raw rerun](raw.json) uses the Milestone 2 schema. At 2,500 jobs FIFO, SJF and hybrid claim p95 were 43.81, 49.03 and 51.81 ms. At 25,000 they were 32.78, 38.72 and 40.39 ms. Rust compilation competed for the two CPU cores. This run confirms correctness under load. It cannot quantify a speedup. These repeated claims only update the manifest. Full SQLite epoch copying remains a cost.

Follow the Mongo setup in ../milestone2/REPORT.md. From milestone2 run cargo build --release --locked, python verify.py --bench and python summarize.py. Save the newly generated results/raw.json separately to preserve the baseline. From the checkout root run v3/gate.sh milestone2 tests/test_sqlite_state.py tests/test_sqlite_bounded_row_comparison.py.
