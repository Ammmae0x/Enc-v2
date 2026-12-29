# M4 · Public media checkpoint

The native client validates HTTP(S) destinations, rejects credentials and non-default ports, validates the complete DNS result before pinning and checks the connected peer. Each redirect gets a fresh client without environment proxies or an ambient cookie jar. TLS verification stays enabled. Range fanout requires a strong entity tag, ordered byte boundaries and exact lengths. Downloads publish via a temporary file without overwriting an existing destination. Clear finite media playlists are bounded to 4,096 segments. Unsupported HLS forms and protected responses fail closed.

[Policies](policies.json) contains V2's 3,073 registered roots with tier and transfer defaults. The code uses range, fragment and stall limits. It does not forward stored referers, credentials or arbitrary headers. Alternatives are caller-supplied, same-path HTTPS members of the Bunkr, Pixeldrain or Filester families without query parameters. The circuit table has 256 hosts and at most 20 failures per host. The worker has one admission permit and runs Python in isolated mode with an empty inherited environment. It preloads yt-dlp and all 18 local classes, installs a Linux seccomp syscall allowlist, then receives the URL. Resource and message caps and the process-group monitor bound each invocation. The broker accepts only GET and HEAD. Requests requiring login, cookies, guest account creation, POST credentials or challenge completion are refused.

[Worker evidence](worker-results.json) shows 18 adapters before GenericIE, two kernel-level denials, and a synthetic HTML5 clip extracted from one IPC response. [Downloader evidence](downloads.txt) shows identical SHA-256 output for 8 MiB of HTTP ranges and HLS segments. Synthetic in-process responses have 5 ms injected delay per chunk and no bandwidth shaping. This measures assembly and publication, not public Internet speed. Browser challenge markers, mixed DNS, reserved IPs, bad range boundaries, playlist rejection, breaker threshold and registry lookup have Rust tests. No external media was fetched. Registration alone does not prove successful extraction across the domain matrix. Live redirects, TLS failures, sustained throughput, complex playlists and separate audio/video formats still need qualification. No dashboard intake or end-to-end daemon claim is made here.

Run with the V2 venv, Linux libseccomp and the pinned archive available. The first cancellation test hit V2's 2 GiB free-space guard before creating scratch storage. Cleaning generated Rust build artifacts restored headroom. Preserve that disk reserve for the suite.

```bash
./milestone2/oracle.sh ../milestone4/registry.py
python milestone4/replay.py
(cd v3 && CARGO_TARGET_DIR=../milestone2/target cargo test --locked replay_transfer -- --nocapture)
v3/gate.sh v3 tests/test_ytdlp_worker_diagnostics.py tests/test_ytdlp_smart_intake.py
```

The strict gate passed 7 Rust tests, 42 V2 tests, Ruff, Clippy, formatting and dashboard checks.
