# Enc-v3 single-node Rust architecture and offline qualification

## Review scope

This branch stages a Rust daemon with Axum, a SQLite WAL queue, MongoDB generation manifests, a bounded grammers transport boundary, native HTTP/HLS intake, an isolated on-demand Python extractor, supervised FFmpeg processes and cgroup v2 resource checks. It retains Telegram and legacy TurboViPlay delivery. The disconnected rehearsal is for review only. Keep V2 in production.

## Upstream sync

Synced main at `e34041d9b63c0601d575b132d4dcde60ad7d780b`. Wave 10 extends the generated host registry from 5,639 to 5,849 policies. The focused Wave 8a, 9 and 10 suites passed all 46 tests. A policy entry alone does not verify playback from a live host.

## Historical measurements

The [earlier qualification report](milestone7/REPORT.md) measured disconnected RSS of 78.13 MiB for V2 and 22.87 MiB for V3, median local launch of 1,442 ms and 168.58 ms, and hot single-client full-queue p95 of 55.520 ms and 0.588 ms. These fixture measurements predate this revision. They exclude live Telegram and cannot predict Railway performance under sustained load.

## Offline status

The [Wave 10 verification](parity/WAVE10.md) and [offline coverage report](parity/CLOSING.md) detail the local checks. The standalone 154-route scan reported zero 501 responses. Separate SQLite and MongoDB checks cover torrent admission, transient retry and 105 settings. Coverage includes partial paths for 106/106 command aliases, 42/42 callbacks and 174/174 button expressions, including 11 dynamic delegates. Full behavioral parity remains unproven. The [inventory](parity/OPEN_ITEMS.md) identifies 579 offline OPEN rows plus partial classifications.

## Cutover blockers

- Complete the remaining offline coverage and V2 behavioral comparison.
- Run the isolated Telegram transport probe with staging credentials.
- Qualify the Fedora 42 image and pinned FFmpeg.
- Complete a matched 24-hour 1 GiB Railway soak.

Keep the PR open until the required CI and isolated staging gates have been verified. Keep production V2 untouched during testing.
