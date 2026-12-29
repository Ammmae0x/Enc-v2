# Draft • Enc-v3 single-node Rust architecture and offline qualification

## Review scope

This branch stages a Rust daemon with Axum, a SQLite WAL queue, MongoDB generation manifests, a bounded grammers transport boundary, native HTTP/HLS intake, an isolated on-demand Python extractor, supervised FFmpeg processes and cgroup v2 resource checks. It retains Telegram and legacy TurboViPlay delivery. The disconnected rehearsal is for review only. Keep V2 in production.

## Historical measurements

The [earlier qualification report](milestone7/REPORT.md) measured disconnected RSS of 78.13 MiB for V2 and 22.87 MiB for V3, median local launch of 1,442 ms and 168.58 ms, and hot single-client full-queue p95 of 55.520 ms and 0.588 ms. These fixture measurements predate this revision. They exclude live Telegram and cannot predict Railway performance under sustained load.

## Offline status

The [latest qualification](parity/CLOSING.md) records 77 passing Rust tests, 34 passing Wave 8a/9 tests, strict Clippy, rustfmt and Ruff. The standalone 154-route scan reported zero 501 responses. Separate SQLite and MongoDB checks cover torrent admission, transient retry and 105 settings. All 106 command aliases, 42 callbacks and 174 button expressions have partial paths. Full behavioral parity remains unproven. The [inventory](parity/OPEN_ITEMS.md) identifies 579 offline OPEN rows plus partial classifications.

## Cutover blockers

- Complete the remaining offline coverage and V2 behavioral comparison.
- Run the isolated Telegram transport probe with staging credentials.
- Qualify the Fedora 42 image and pinned FFmpeg.
- Complete a matched 24-hour 1 GiB Railway soak.

No merge or deployment is requested.
