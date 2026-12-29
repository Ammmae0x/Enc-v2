# Wave 10 local verification

Synced upstream `e34041d9b63c0601d575b132d4dcde60ad7d780b` into the feature branch. The Wave 9 media sources and tests matched the previous upstream snapshot, so the conflicting files were resolved to the Wave 10 versions. The V3 visual worker extension is preserved. Upstream CI scripts and workflow definitions match the fetched revision.

The isolated registry generator added 210 policies for a total of 5,849. The frozen ADR inventory and [offline limitations](CLOSING.md) still apply. Host counts do not imply live extraction success.

All three Rust workspaces passed formatting and all-target Clippy with warnings denied. The locked test run passed 64 V3, nine state and four transport tests. It included the owner panel replay against disposable loopback MongoDB. Ruff passed. The focused Wave 8a, 9 and 10 suites passed 46 tests. The 154-route authorization scan matched the prior trace byte-for-byte, including zero owner 501 responses. The durable test exercised alternate torrent and transient retry requests, SQLite-backed writes and rehydration of 105 settings.

Reproduce with the [previous gate commands](CLOSING.md#verification), adding `tests/test_media_expansion_wave10.py` to the focused pytest invocation. Regenerate policies with `python -I milestone4/registry.py`. See [gate output](wave10-gates.txt). No live credentials were used. These results do not establish staging RSS or boot time.
