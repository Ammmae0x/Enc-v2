# Enc-v3 • ADR 001 • Single-node architecture

**Status — Offline parity remains open.** See the [latest parity evidence](parity/CONTINUATION.md). See [qualification](milestone7/REPORT.md), [coverage ledger](milestone7/coverage.json), [storage optimization](milestone2.5/REPORT.md), [dashboard](milestone3/REPORT.md), [intake](milestone4/REPORT.md), [media](milestone5/REPORT.md) and [integration](milestone6/REPORT.md). The approved source remains V2 at `6d5b82a5c5aec21a7dee86d798ee24e3dda56111`. Retain V2 until functional parity, resource and live gates pass.

**Provisional decision — Architecture 1.** Use a Rust control and data plane with grammers behind a transport interface. Keep the extractor ecosystem in a short-lived, restricted Python process. Require a Telegram feasibility test before investing in the port. Keep V2 as the only production implementation until the release gates below pass.

Two findings change the performance case. A 50-row dashboard page already met 10 ms p95 in a local run. Rebuilding 2,500 rows for an unchanged poll was substantially slower. Also, V2 already isolates yt-dlp. The defensible memory opportunity is the resident Python application and its working set. The local boot measurement supports roughly **43–53 MiB** savings at a 25–35 MiB target. A 100 MiB saving requires a connected V2 baseline of at least 125–135 MiB and equivalent cgroup measurements.

**Approved scope.** Retain legacy TurboViPlay upload, existing delivery links, Telegram-only, Turbo-only and dual delivery, credentials, folder settings, cancellation, retries and per-target receipts. TurboCrIE public input remains separate. No new external delivery providers or new share-link services, remote workers, external compute, volumes, library graph or mid-encode recovery. Existing metadata lookups and queue grouping remain in scope.

### Mandatory transport gate before cutover

The live Telegram check `enc-transport-probe live` was deferred by the M3–M7 authorization and **blocks cutover**. Require an authorized isolated bot and private test destination, live transport and media behavior, sustained throughput, recovery evidence and connected idle RSS ≤35 MiB. Offline results cannot close this gate.

Milestone 6 must put a bounded admission semaphore and bounded queue at the V3 transport trait boundary in front of grammers-mtsender’s unbounded internal channels. Hold permits through completion or confirmed cancellation, bound bytes and producers, reserve control capacity and test overload. Replace MemorySession with SQLite-backed session and peer persistence, with restricted file access, eviction and restart tests. No Railway volume or new delivery provider is implied. The disconnected checkpoint uses non-waiting admission and separate control/file semaphores with a private SQLx session. The remaining byte, eviction and live requirements stay open. The production transport must not depend on the replay harness.

## 1. What was measured

These are live local V2 process measurements with controlled fixtures. They do not establish deployed Railway performance. Debian 13 x86-64, Python 3.13.5, wzgram 3.1.7 (installed as pyrogram with a wzgram alias), aiohttp 3.14.5, yt-dlp 2026.12.12. Shared cgroup v2, 8,589,934,592-byte limit, 2 CPU quota, ephemeral disk. Docker's requested 1,000,000,000-byte test limit still exposed the parent limit to the guest. No production traffic, account, session, Mongo credentials or Telegram messages. Dockerfile allocator settings were applied. Tests used a disposable git archive, empty application state at first initialization, reusable bytecode and filesystem caches. Host load varied. Neither cold disk nor steady state after real traffic is implied.

### Ordered RSS attribution

Three new processes. Run 1 values below are Linux VmRSS in KiB and elapsed milliseconds from a launcher timestamp immediately before shell dispatch. Import order assigns shared pages to the first importer. Differences include lazy dependencies, allocator retention and measurement overhead. They cannot isolate the exclusive heap of a library.

|Checkpoint|KiB|Added KiB|Elapsed ms|
|---|---:|---:|---:|
|Python entry|7,052|7,052|20.63|
|asyncio, subprocess, logging, futures|16,304|9,252|99.65|
|aiohttp client/core|30,288|13,984|448.53|
|pyrogram / wzgram import|50,080|19,792|816.03|
|bot initialization including disconnected client|52,456|2,376|851.89|
|media_registry|53,516|1,060|860.19|
|local DB module and SQLite initialization|62,468|8,952|1,006.67|
|bot.__main__ imports including startup and workers|77,344|14,876|1,287.08|
|web server imports and handler registration|79,860|2,516|1,433.19|
|create_app, startup hooks and listening socket|80,004|144|1,441.54|
|2,500 queue entries and metadata|81,268|1,264|1,451.76|
|After full requests|86,256|4,988|4,964.02|
|After conditional requests|83,932|−2,324|8,409.19|

Listen RSS across runs was 80,004 / 79,980 / 80,000 KiB. Median **78.13 MiB**. Listen time 1,442 / 1,795 / 1,033 ms. The separately instrumented run retained 83,784 KiB after GC against 81,080 KiB seeded. The 2,704 KiB difference includes the HTTP client, buffers, caches and allocator. Only display timezone and revision had populated module-level functools LRU wrappers in that scan. Peer, media-session, history, Mongo and busy prefetch caches are unpopulated or missing here. VmRSS cannot give exact per-cache ownership. Collect allocation deltas in a separate tracing run, alongside smaps_rollup PSS/private pages and entry counts before and after controlled cache fills, expiry and idle recovery.

### Queue latency

Real V2 aiohttp application on loopback, fixture bearer auth, same-process client, one outstanding GET, keepalive, through last response byte. Synthetic names, priority and size metadata modeled on tests/test_dashboard_queue_conditional.py. First three requests discarded per mode, 100 retained, nearest-rank p95, valid unchanged token verified. Page probes include lightweight timing wrappers. No client JSON rendering, WAN, TLS, mutation or concurrent encode load.

|GET /api/queue shape|Full bytes|Full p95 ms|Unchanged p95 ms, 102 bytes|
|---|---:|---:|---:|
|All rows, run 1|1,191,649|47.232|60.610|
|All rows, run 2|1,191,649|152.144|73.079|
|All rows, run 3|1,191,649|55.520|30.505|
|First mobile page, 30|14,619|8.738|12.321|
|First desktop page, 50|24,119|6.912|7.878|
|First page, 250|119,271|8.386|9.237|

Median of full-queue run p95s was **55.520 ms** for full and **60.610 ms** for unchanged. Separate timing wrappers measured mean projection at 16.40 / 15.11 ms and serialization plus hashing at 9.51 / 8.67 ms respectively. In bot/web/api.py lines 155–218, preset and ready-size reads precede a queue-locked projection. Serialization and SHA-256 run after unlocking and before the token comparison. Even paged queries scan entries in api_queue_view.py:222. Cache immutable projections by all changing inputs, preserving tokens and visibility. A single queue version misses live stage and cache changes.

### Active phases and memory accounting

Same seeded processes after polling. Linux VmHWM reset per phase via clear_refs mode 5. Child VmRSS sampled every 5 ms, so brief spikes may be missed. Figures are maxima across three runs. Parent and child maxima need not coincide.

|Workload|Parent high water KiB|Child peak KiB|Measured behavior|
|---|---:|---:|---|
|Dashboard polls|88,500|—|86.43 MiB process peak|
|yt-dlp offline info JSON simulation|83,980|39,832|0.58–2.20 s, exit 0|
|FFmpeg x265|83,980|259,524|4.15–8.52 s, exit 0|
|V2 DirectHTTP four ranges|87,848|—|155.50 / 306.11 / 192.58 MiB/s internal timer|
|wzgram save_file|96,292|—|2.86–2.87 s for 32 MiB, simulated acknowledgements|

- DirectHTTP._fetch_http wrote a sparse 32 MiB fixture's bytes to disk. The fixture server shares parent RSS. A test-only transport accepted exactly its loopback URL. This measures range assembly and disk/cache traffic, excluding public DNS and TLS. Upload used the real read, pacing and part pipeline with stubbed DC/pool and 10 ms RPC responses. It excludes network sessions, wire encryption, Telegram limits and delivery confirmation.
- Dockerfile x86-64 archive SHA-256 `3bd3f0fbc19de29dc1ab395ca8539cd4f202d6a95be6a7ff7a8e2ddb966f92da` verified. FFmpeg n8.1.3-1018-g945159fc5b-20261130, 4 s testsrc2 1280×720 at 24 fps, libx265 fast, pools=2, frame-threads=2, null mux. Parent supervised the actual binary from the probe. Full V2 orchestration, filters and real inputs remain unmeasured. yt-dlp used isolated CLI simulation on local metadata, excluding host extraction. V2 already spawns python -I in utils/ytdlp_utils.py:700 and its worker also downloads and merges streams. Extraction-only parity must be proven for those paths.
- FFmpeg alone reached **253.44 MiB**, roughly three times this parent. Dropping Python from the parent cannot shrink x265 reference frames. Run 1 shared cgroup file was 985,168 KiB before and after encode and download, shmem 216 KiB. These are whole-environment gauges with unrelated cached data. No valid job-specific file charge follows from them. Never add file to RSS or count shmem twice. Child exit frees its private mappings while kernel cache may remain.
- A local Fedora 42 build stopped at DNF metadata retrieval with HTTP 403 for mirrors.fedoraproject.org. No complete V2 image size was obtained. Fedora base size would omit FFmpeg, ffprobe, Python, ONNX, fonts, CTranslate2 and bundled speech models. The supplied 120–150 MiB production estimate is unverified.

**Validation performed.** 382 focused V2 tests passed across dashboard queue conditional polling, media expansion waves, web security hardening, queue intelligence and RAM budget/governor. No claim of full CI, external host verification, MTProto login or V3 benchmarks. The companion evidence archive contains raw samples and audit-only probes.

## 2. Architecture decision and budget

Planning ranges only, deliberately falsifiable. Assume Linux amd64, Fedora 42 multi-stage builds, stripped release artifacts, TLS, SQLite, Mongo and Telegram connected, two runtime threads, one foreground job and one bounded delivery. RSS excludes optional child processes except that both resident processes count in option 2. Image estimates are uncompressed including equivalent local models. CI assumes four vCPU Linux, clean dependency caches, ordinary registry access and one platform including image assembly, excluding tests.

|Choice|Idle / active peak MiB|Native binary MiB|Image GiB|Cold CI min|Decision factor|
|---|---|---|---|---|---|
|1 Rust, grammers, ephemeral Python|25–35 / 45–70|18–36|1.7–3.2|18–40|Selected. Explicit ownership, no tracing GC in daemon, highest transport port risk|
|2 Rust + resident wzgram via Unix socket or PyO3|55–95 / 80–145|12–28|1.8–3.4|15–35|Preserves Telegram implementation but resident interpreter and transport consume the budget before a Rust worker|
|3 Go, gotd, ephemeral Python|30–55 / 55–105|22–50|1.7–3.2|10–28|Viable throughput, faster builds possible, heap growth and GC scheduling conflict with zero GC requirement|

The estimates are engineering budgets with low confidence until linked and measured. Option 2 already costs about 35 MiB for Python, standard imports and the observed wzgram increment even if the aiohttp increment vanished. A sub-15 MiB Rust process would not resolve that. PyO3 retains the GIL for Python work and couples failure domains. A socket adds framing, copies and two shutdown paths. Go's GOMEMLIMIT is soft and does not cover all native memory or child RSS. Rust still has allocator stalls, scheduler delays and blocking syscalls. Optional Python workers have their own GIL and GC. No zero-overhead or universal zero-copy claim.

**Rust idle allocation plan** in MiB at the ceiling — 10 touched binary/runtime/shared pages, 6 Telegram state, 5 TLS and Mongo pools, 4 SQLite including page cache, 5 queue projections and HTTP, 5 allocator, stacks and telemetry. Active increment up to 35 for bounded transport buffers, mutable projections, mux metadata and temporary allocations. Use release LTO, limited features and stripped symbols. Bundle versioned extractor packages separately from the executable. Pin base digest, dependencies, model hashes and both FFmpeg tools. Keep native model runners and dependencies for optional work. Do not download models on the request path. Test image reproducibility and Fedora package availability before committing to CI time.

### Transport risk and early rejection criteria

|Client|What carries over|Required evidence and cost|
|---|---|---|
|wzgram 3.1.7|Reference event adapters, file IDs, queue and upload pacing, adaptive GetFile and media sessions|Replay V2 event transcripts and compare effects. Retaining it permanently fails the control-plane constraint|
|grammers|Rust async interface and raw TL access, one runtime|High risk. Check layer coverage and bot authorization, reconnect/update gaps, peer access hashes, DC migration, flood waits, stale file reference refresh, CDN redirects, cancellation, part ordering, album/thumbnail/cover and large-file semantics. No session or file-ID compatibility assumed|
|TDLib|Native managed Telegram database, update processing and transfers|C++ runtime, FFI, persistence and internal threads/caches need independent RSS and shutdown measurements. File and message identifiers require translation. Fallback requires another ADR|
|gotd|Go MTProto and generated TL surface|Same wire and session migration gates as grammers, plus allocation and pause histograms under parallel transfers. No automatic compatibility with wzgram objects|

Use a transport trait for updates, callback answers, message edits, download chunks, delivery receipts, retry classification and shutdown. Preserve message IDs, chat/thread context, spoiler flags, captions/entities, reply fallback, exact variant reuse and owner checks. Prefer fresh authorized bot login with isolated sessions. Resolve legacy references through source messages, retain mapping or block migration when impossible. Never run competing consumers on one production account. A missing mandatory method, failed fixture or unstable RSS stops the port for review. No silent Bot API substitution.

## 3. Execution design

One Rust process owns all durable mutations, Telegram updates, web auth, queue admission, the HTTP client, telemetry and children. Tokio and axum serve the existing static application and API. Use rustls, bounded hyper connections, sqlx SQLite WAL and the official async MongoDB driver. Keep blocking I/O off reactor threads. One ordered command channel with 128 entries, dedicated cancellation lane, one SQLite writer, two readers and two Mongo application connections plus monitored driver overhead. Return retryable busy responses without losing accepted commands. Use monotonic deadlines throughout.

|V2 capability and fault boundary|V3 responsibility and acceptance invariant|
|---|---|
|Startup, settings, scheduled work, RSS, owner and temporary access|bootstrap and config validate legacy names, units, defaults, casts and precedence. Restore tombstones before opening mutations. Preserve Cairo window transitions and per-rule automation|
|Telegram command suffix, @mention, aliases, help, direct events|telegram::commands validates prefixes and original role/argument rules. Group 1 photo → telegram::thumbnail::save_thumb. Group 2 video/document → telegram::intake::enqueue_pencode_message. Deduplicate update IDs durably|
|Buttons, edits, overflow, stale jobs, approvals|telegram::callbacks preserves registration order, ownership, confirmations and fallback. Enforce 64 UTF-8 bytes, 48-byte compact threshold, epoch tokens, bounded TTL, stale denial and one answer per callback|
|Queue, batches, filters, named views, priority, undo, import/export, quarantine|queue::scheduler preserves eligible tiers, protected slots, active ownership, pause after current, drain and reorder revisions. FIFO stable, SJF history bucket then duration then bytes/1e6 then infinity. Smart Hybrid ages cost by 1+age/1800, promotes at 21,600 s before front jobs within tier, stamps missing ages|
|Discovery and download|ingress validates direct, Telegram, collection, RSS and supported local torrent integrations. Preserve disabled dependency messages. No remote clients, arbitrary peer egress or unguarded torrent fetching. Public peer/tracker validation and single-node sandbox required before enabling any torrent path|
|Probe and preparation|pipeline::transcode_prep freezes recipe, naming, track maps, metadata, pre/post-probe rules, classifier, smart skip, reuse, efficient remux, calibration and ladder choices per job|
|Encode, studio and quality|pipeline::transcode_encode and encode preserve preset tests, custom arguments, mux, trimming, chapters, downscale, WPP, HDR/color, rotation, crop, cleanup, watermarks, subtitle mapping/hardsub, audio, target size, SSIM, sanity checks and retry ladders|
|Post-processing and delivery|pipeline::transcode_post and delivery preserve sample, storyboard, frame selection, screenshot/gallery, sheets, STT, OCR where available, thumbnails, covers, subtitles, split, dump, quiet digest, forwarding and Telegram retry. One pending delivery slot and one active owner, cleanup after receipts|
|Operations and Mini App|web and ui preserve overview, live compare, progress stream, queue, intake, presets, workflows, autorules, feeds, analytics, history media, backups, settings, logs, host reset, health, sessions, PWA and Telegram initData|
|Observability|services::telemetry preserves RAM_FIELDS, job timelines, errors, alerts, webhooks, history and memory blackbox. Expose Rust allocation data honestly where tracemalloc is Python-specific. Keep compatibility schema with an explicit unavailable reason where semantics cannot match|

### Persistence, caching and restart

- V2 sqlite_state.py uses WAL, synchronous NORMAL, 32 cached statements and ordered stores/records. startup/before.py hydrates five Mongo collections keyed by bot ID. db_utils.py shields pending writes, guards unhydrated keys and reconciles snapshots. Preserve composite queue keys, order, legacy numeric values, deletion sentinels and batch/meta atomicity. Existing file-backed settings and overrides must round trip too.
- Stage mutations in a SQLite FULL transaction with operation ID, expected generation and outbox. Write immutable bounded Mongo chunks, then majority-acknowledged compare-and-set of one generation manifest per bot. Keep chunks below 4 MiB to avoid BSON limits. Publish locally and acknowledge only after durable commit. Reject or explicitly defer writes during Mongo outage. An ephemeral outbox alone gives no redeploy durability. Read back ambiguous commits by operation ID. Hydrate the latest complete generation, ignore uncommitted chunks, bound retention and reconcile local pending receipts. Never replace failed hydration with empty data.
- Shadow-import read-only V2 fixtures via a restricted, offline converter into a separate namespace. No arbitrary pickle execution. Compare normalized counts, order, bytes, permissions and deletion semantics. Never overwrite V2. Before cutover require reverse export and restore rehearsal for post-cutover writes. Recover pending work and quarantine uncertain external sends for reconciliation. Never resume partially encoded files.
- Store the full queue on disk. Index order, identity, eligibility, host and priority. Use snapshot reads with a stable tie-breaker. Cap hot rows at 256 and serialized cache at 4 MiB with byte-weighted LRU and 30 s TTL. Atomically key by projection parameters, authorization scope, queue, status, preset, metadata, time-dependent fields and ready-cache generations. Invalidate at commit and stage changes. Preserve legacy byte hashing and JSON. Stream oversized snapshots from a bounded spool, with a precomputed token. Never cross role boundaries. Benchmark misses and hits separately.
- Initial caps include 2,000 callback tokens with expiry, 512 peers, 256 host records, 1,024 redacted logs capped at 1 KiB each and per-client progress queues of two snapshots. Persist non-evictable work. Apply byte limits before decoding, admission limits on sessions, and backpressure or explicit errors on overflow. No unbounded task spawn, maps, decompression or log streams.

### Network and child isolation

- One outbound policy for intake, extractor requests and results, manifests, nested playlists, segments, redirects, thumbnails, feeds, webhook destinations and mirrors. Canonicalize schemes, ports, IDNA, literal and mapped addresses. Reject credentials, private, loopback, link-local, metadata, reserved and mixed DNS answers. Pin a validated address to the socket, verify peer and TLS hostname, recheck every hop, disable ambient proxies, strip cross-origin secrets and cap hops, bytes and time. Separate fixed infrastructure destinations. Stop on DRM, authentication, paywalls, challenges, Turnstile, BunnyShield or DDoS-Guard. No cookie imports, challenge workarounds or access-control retries.
- One python3 -I extraction child at a time. Pinned trusted imports only. Block independent network and process creation with an OS-enforced sandbox and pass bounded brokered HTTP requests over inherited IPC. Isolated mode alone is insufficient. Verify enforcement on Railway before accepting the design. Reject unsupported protocols explicitly. Track extraction-only differences for split formats, refreshed URLs, headers, short-lived tokens, playlists and custom downloaders. Require offline fixtures and authorized public smoke tests per supported path.
- Preserve extractor priority including custom classes before GenericIE and KVS/HTML5 fallback on allowed public sources. Start at four range requests with shared byte permits. Validate 206, exact Content-Range, stable validators, lengths and media signatures. Use positional writes, atomic rename, guarded single-stream fallback and disk reservations. HLS uses bounded ordered segment windows, byte ranges, discontinuities and local-only muxing. Reject protected streams. Preserve breaker history of 20 per host, 1,800 s expiry, half-open probe and Retry-After. Only existing Bunkr, Pixeldrain and Filester interchangeable public route families qualify for mirrors, never signed queries or denied access.
- All children use fixed executable paths, typed argv, private scratch, minimal environment, process groups, no inherited secrets, bounded drained pipes and group cleanup on timeout, cancellation, panic or shutdown. TERM group, wait with deadline, KILL remaining group, wait and reap descendants even after leader exit. Use a subreaper and test orphaned pipe writers. Never pass remote URLs to FFmpeg. Limit allowed protocols, paths, filters and output names. Reject unsafe shell templates with migration diagnostics. No eval, exec of user code, shell interpolation or innerHTML.
- Use sendfile or equivalent only where transport permits. TLS, Telegram framing and generated CSV require bounded buffers. Stream backups, exports and uploads without whole-file copies. Budget tmpfs as charged shmem. Child-private RSS is reclaimable after exit, filesystem cache is independently managed.

### Resource governor and security gates

Read actual memory.max, memory.current, memory.stat, memory.events, memory.pressure, CPU quota, scratch and shmem capacity. 1,000 MB ≈ 953.7 MiB. Reserve 128 MiB for uncertainty and muxing initially. Charge projected incremental allocations against current headroom once. At 70 MiB daemon, 128 reserve and 100 for overlap, the theoretical remainder is 655.7 MiB before other charges. Use measured p99 codec costs and frame estimates including source decode, output dimensions, bit depth, chroma, references, lookahead, filters, WPP pools and frame threads independently. Admit a single encoder. Prefer reducing speculative work before restricting it.

Start from V2's 260/380 MiB small-host launch floors, 300 MiB overlap guard and pressure signals (80% usage, 70% non-reclaimable, PSI some 5 or full 1). Sample every 250 ms while active, 2 s idle. Verify fd identity and monotonic position via fdinfo before sliding WILLNEED/DONTNEED on safe regular files. Bound read-ahead to 8 MiB and leave a lag for seeks. Skip advice on unstable offsets. Guard tmpfs by available space and measured headroom, fall back to disk. On pressure stop staging and prefetch, shrink pools for future launches, preserve running codec settings. On OOM enter 600 s conservative mode. Measure p99 tick CPU below 1 ms separately from async I/O wall time.

Preserve owner/admin/operator/viewer/ingest permissions, scoped hashed keys, deny-by-default method/path checks including HEAD, OTP expiry and replay limits, Telegram approval binding, Mini App signature and freshness, session revocation, secure cookie flags, CSRF and Origin enforcement. Retain strict CSP, text-only DOM updates, request and account throttles, redacted audit records and bounded SSE fanout. Never log raw URLs, tokens, request bodies, OTPs, sessions or child stderr. Test backup restore, archive paths, formula injection, untrusted metadata, telemetry and failure messages. On SIGTERM close admission, drain bounded in-flight work, commit receipts, reap groups, checkpoint WAL and close connections within the platform deadline.

## 4. Delivery after approval

Each milestone produces a separately buildable, versioned local artifact with deterministic fixtures. Keep V2 runnable and authoritative throughout. CI replays every inventory row against the V2 oracle, requiring exact behavior on all migrated rows. Unported rows remain visible, run against V2 and block final release. A skip, unclassified row, missing fixture or changed owner fails the coverage gate. Normalize only documented nondeterminism such as clocks and generated identifiers. Record environment, raw samples, errors and peak memory on every run.

|Milestone|Build and automated parity gate|Benchmark and exit criterion|
|---|---|---|
|1. Contract capture and transport feasibility|Offline replay runner plus standalone grammers probe. Golden commands, callbacks, auth, messages, media IDs, cancellation, DC migration, flood waits, upload parts and reconnect. Authorized isolated test account required for live checks|Compare transport RSS, event lag and transfer throughput to wzgram. Stop for review if any essential transport operation is missing or budget cannot fit|
|2. Durable queue|Standalone storage and scheduler harness. Import all stores, compare FIFO/SJF/Smart Hybrid traces, tie/aging, protected batches, dedup and undo. Kill at each commit boundary and restore from Mongo alone|Measure 2,500 and 25,000 jobs, claim p95, WAL growth, RSS plateau, hydrate time. Zero lost acknowledged mutations|
|3. Dashboard and Mini App|Local axum server with replay state and original assets. Diff every route, method, headers, status, JSON, pagination and stream, all roles, OTP/CSRF/initData failures, DOM and PWA checks|p95 below 10 ms for 2,500-job queue scenarios, including changed pages and full/conditional snapshots. Record invalidation cost and slow-reader memory|
|4. Public media intake|Standalone broker, restricted extractor and native downloader. Replay registry classifications, adapter precedence, collection caps, playlists, range errors, mirrors, DNS changes, TLS failures and protected-content refusal|Compare output hashes, throughput and RSS at controlled bandwidth/RTT. Zero unsolicited egress, idle Python processes or orphan groups|
|5. Media execution|CLI worker on generated clips. Compare plans and ffprobe output, tracks, timing, quality tolerances, presets, studio, watermark, crop, subtitles, STT, previews and retry paths. Replay pressure and OOM traces|Measure fps, quality, cgroup peaks, PSI, staging and governor CPU. No OOM, tick p99 below 1 ms CPU, cooldown 600 s|
|6. Telegram and operations integration|Local integrated daemon. Replay every alias, callback, listener, enqueue, cancel, edit, progress, upload, gallery, forwarding, RSS, alerts, backup and shutdown. Inject stale tokens and duplicate updates|Measure stage overlap, event p95, upload throughput, peak RSS and backlog drain. No duplicate committed deliveries or leaked jobs|
|7. Release qualification|Reproducible Fedora image and side-by-side report. Run full migration/rollback, security, all V2 and V3 contracts, fault injection and 24 h soak. Document every scope exception|All allowed contracts green, measured targets met under actual limit, no memory drift or throughput regression. Stop for separate release authorization|

**Benchmark protocol.** Interleave V2 and V3 on the same isolated 1,000,000,000-byte cgroup, fixed CPU quota, swap policy and fixtures. Verify the limits from inside each run. Record cold process launch to bind, authenticated readiness and hydrated queue readiness separately over 30 starts. Gate local cold boot below 500 ms without declaring an unhydrated service ready. Sample connected idle after 10 minutes, after cache churn and after drain. Record parent RSS/PSS, all children, memory.peak, file, anon, shmem, PSI and OOM events. Repeat local and representative controlled network transfers at least five times. Run 1,000 measured requests per shape at concurrency 1 and 8 with and without mutations and simultaneous encoding. Publish p50/p95/p99 and error rates. Separate loopback latency from end-user WAN latency and time to first byte from complete body. Require no throughput regression at matched quality. Measure compressed layers and uncompressed image separately.

|Required comparison|V2 local evidence|V3 gate or projection|Still required|
|---|---|---|---|
|Idle|78.13 MiB disconnected|≤35 MiB, aim 25|Connected pair, cgroup savings|
|Download daemon|85.79 MiB peak|45–70 MiB forecast|Matched network and disk|
|Encode daemon|82.01 MiB supervising|45–70 MiB forecast|Full pipeline and output quality|
|Upload daemon|94.04 MiB mock RPC|45–70 MiB forecast|Live authorized DC|
|Queue p95|55.52 ms full, 6.912 ms desktop page|<10 ms|Concurrent reads, writes and encode|
|Download rate|192.58 MiB/s median fixture|Meet or exceed matched V2|WAN and HLS|
|Startup|1.442 s median local bind|<500 ms|Cold disk, session and hydration|
|Image|Build blocked|1.7–3.2 GiB estimate|Both images and clean CI timing|

Mandatory CI includes cargo fmt --check, cargo clippy --all-targets --all-features -- -D warnings, cargo test --workspace, ruff check ., pytest, Node syntax and dashboard regression scripts, dependency and secret checks. Keep a machine-readable coverage ledger with source, owner, case ID, comparison, status and exception reason. No deployment or push is implied by a green report.

## 5. Feature parity matrix

**Reading the inventory.** Rows are migration obligations, not claims of implemented parity. Commands come from bot/__main__.py decorators including filters.command. The slash and exclamation symbols in a single cell are alternative prefixes. Preserve CMD_SUFFIX and optional bot mentions. The two incoming media listeners are mapped in section 3. Callback filters come from actual CallbackQueryHandler calls in bot/workers/handlers/e_callbacks.py, including group 99, rather than its stale summary of 38. Dynamic data templates require parameterized tests. HTTP rows are the instantiated create_app router including 44 GET, 44 HEAD and 66 POST registrations. Generic web::read and web::mutation owners dispatch by the exact listed path. Login and the ten VIEWS share the dashboard and Mini App.

For grouped inventories each listed name maps individually to its section owner. The module crosswalk names implementation responsibilities within those public boundaries. Function names include nested helpers and repeated names are collapsed within a file. Environment keys include deployment defaults and child/build variables, without values. Config attributes are a separate namespace. Mongo fields are grouped by physical collection, SQLite logical stores by bootstrap observation. Preserve the users/t_users mapping, overrides and deletion sentinels.

The 3,073 entries are unique ALL_EXTRACTOR_DOMAINS values classified with get_host_policy on HTTPS root URLs. Specific paths and subdomains can override policy. This is registry evidence, not proof of 3,073 currently functioning remote services. Upstream extractor names reflect the installed package, including generic, disabled or otherwise ineligible classes. Restrict execution to public legal non-DRM cases. Every listed domain requires classification, canonicalization, redirect and refusal tests. Each supported extractor also needs a successful authorized fixture. Dynamic runtime branches, live site availability and behavioral equivalence remain to be verified.

### Command names and aliases (106)

| Name | Prefixes | __main__.py line | Dispatch key | V3 |
|---|---|---|---|---|
| `start` | `/` | `172` | `start` | `telegram::commands::start` |
| `ping` | `/` | `176` | `up` | `telegram::commands::up` |
| `help` | `/` | `180` | `help_` | `telegram::commands::help_` |
| `showthumb` | `/` | `184` | `getthumb` | `telegram::commands::getthumb` |
| `delthumb` | `/` | `188` | `del_thumb` | `telegram::commands::del_thumb` |
| `status` | `/` | `192` | `status` | `telegram::commands::status` |
| `health` | `/` | `196` | `health_cmd` | `telegram::commands::health_cmd` |
| `restart` | `/` | `202` | `restart` | `telegram::commands::restart` |
| `nuke` | `/` | `208` | `nuke` | `telegram::commands::nuke` |
| `update` | `/` | `212` | `update2` | `telegram::commands::update2` |
| `clean` | `/` | `218` | `clean` | `telegram::commands::clean` |
| `cancelall` | `/` | `218` | `clean` | `telegram::commands::clean` |
| `clear` | `/` | `222` | `clearqueue` | `telegram::commands::clearqueue` |
| `cancel` | `/` | `226` | `cancel_active_encode_cmd` | `telegram::commands::cancel_active_encode_cmd` |
| `skip` | `/` | `226` | `cancel_active_encode_cmd` | `telegram::commands::cancel_active_encode_cmd` |
| `permit` | `/` | `230` | `temp_auth` | `telegram::commands::temp_auth` |
| `unpermit` | `/` | `234` | `temp_unauth` | `telegram::commands::temp_unauth` |
| `groupenc` | `/` | `238` | `allowgroupenc` | `telegram::commands::allowgroupenc` |
| `parse` | `/` | `242` | `discap` | `telegram::commands::discap` |
| `v` | `/` | `246` | `version2` | `telegram::commands::version2` |
| `filter` | `/` | `250` | `filter_` | `telegram::commands::filter_` |
| `vfilter` | `/` | `254` | `vfilter` | `telegram::commands::vfilter` |
| `delfilter` | `/` | `258` | `rmfilter` | `telegram::commands::rmfilter` |
| `mset` | `/` | `262` | `set_mux_args` | `telegram::commands::set_mux_args` |
| `mget` | `/` | `266` | `get_mux_args` | `telegram::commands::get_mux_args` |
| `get` | `/` | `270` | `check` | `telegram::commands::check` |
| `set` | `/` | `274` | `change` | `telegram::commands::change` |
| `reset` | `/` | `278` | `reffmpeg` | `telegram::commands::reffmpeg` |
| `lock` | `/` | `282` | `pause` | `telegram::commands::pause` |
| `pause` | `/` | `282` | `pause` | `telegram::commands::pause` |
| `pauseafter` | `/` | `286` | `pauseafter` | `telegram::commands::pauseafter` |
| `rss` | `/` | `290` | `rss_handler` | `telegram::commands::rss_handler` |
| `leech` | `/` | `300` | `enleech` | `telegram::commands::enleech` |
| `l` | `/` | `300` | `enleech` | `telegram::commands::enleech` |
| `qbleech` | `/` | `304` | `enleech2` | `telegram::commands::enleech2` |
| `ql` | `/` | `304` | `enleech2` | `telegram::commands::enleech2` |
| `list` | `/!` | `308` | `en_list` | `telegram::commands::en_list` |
| `select` | `/` | `312` | `enselect` | `telegram::commands::enselect` |
| `s` | `/` | `312` | `enselect` | `telegram::commands::enselect` |
| `add` | `/` | `316` | `addqueue` | `telegram::commands::addqueue` |
| `releech` | `/` | `316` | `addqueue` | `telegram::commands::addqueue` |
| `ladder` | `/` | `320` | `ladder_cmd` | `telegram::commands::ladder_cmd` |
| `m` | `/` | `324` | `getminfo` | `telegram::commands::getminfo` |
| `mediainfo` | `/` | `324` | `getminfo` | `telegram::commands::getminfo` |
| `download` | `/!` | `328` | `en_download` | `telegram::commands::en_download` |
| `dl` | `/!` | `328` | `en_download` | `telegram::commands::en_download` |
| `upload` | `/!` | `332` | `en_upload` | `telegram::commands::en_upload` |
| `ul` | `/!` | `332` | `en_upload` | `telegram::commands::en_upload` |
| `rename` | `/!` | `336` | `en_rename` | `telegram::commands::en_rename` |
| `rn` | `/!` | `336` | `en_rename` | `telegram::commands::en_rename` |
| `mux` | `/!` | `340` | `en_mux` | `telegram::commands::en_mux` |
| `sample` | `/` | `344` | `sample_cmd` | `telegram::commands::sample_cmd` |
| `highlights` | `/` | `344` | `sample_cmd` | `telegram::commands::sample_cmd` |
| `hl` | `/` | `344` | `sample_cmd` | `telegram::commands::sample_cmd` |
| `crftest` | `/` | `348` | `crftest_cmd` | `telegram::commands::crftest_cmd` |
| `trim` | `/` | `352` | `trim_cmd` | `telegram::commands::trim_cmd` |
| `split` | `/` | `356` | `split_cmd` | `telegram::commands::split_cmd` |
| `tracks` | `/` | `360` | `tracks_cmd` | `telegram::commands::tracks_cmd` |
| `diff` | `/` | `364` | `diff_cmd` | `telegram::commands::diff_cmd` |
| `norm` | `/` | `368` | `norm_cmd` | `telegram::commands::norm_cmd` |
| `hardsub` | `/` | `372` | `hardsub_cmd` | `telegram::commands::hardsub_cmd` |
| `compare` | `/` | `376` | `compare_cmd` | `telegram::commands::compare_cmd` |
| `digest` | `/` | `380` | `digest_cmd` | `telegram::commands::digest_cmd` |
| `abtest` | `/` | `384` | `abtest_cmd` | `telegram::commands::abtest_cmd` |
| `probe` | `/` | `388` | `probe_cmd` | `telegram::commands::probe_cmd` |
| `history` | `/` | `392` | `history_cmd` | `telegram::commands::history_cmd` |
| `estats` | `/` | `392` | `history_cmd` | `telegram::commands::history_cmd` |
| `stats` | `/` | `392` | `history_cmd` | `telegram::commands::history_cmd` |
| `disk` | `/` | `396` | `disk_cmd` | `telegram::commands::disk_cmd` |
| `quiet` | `/` | `400` | `quiet_cmd` | `telegram::commands::quiet_cmd` |
| `failed` | `/` | `404` | `failed_cmd` | `telegram::commands::failed_cmd` |
| `preset` | `/` | `408` | `preset_cmd` | `telegram::commands::preset_cmd` |
| `window` | `/` | `412` | `window_cmd` | `telegram::commands::window_cmd` |
| `sheet` | `/` | `416` | `sheet_cmd` | `telegram::commands::sheet_cmd` |
| `web` | `/` | `420` | `web_cmd` | `telegram::commands::web_cmd` |
| `dashboard` | `/` | `425` | `dashboard_cmd` | `telegram::commands::dashboard_cmd` |
| `wrapped` | `/` | `430` | `wrapped_cmd` | `telegram::commands::wrapped_cmd` |
| `settings` | `/` | `435` | `settings_cmd` | `telegram::commands::settings_cmd` |
| `spoiler` | `/` | `439` | `spoiler_cmd` | `telegram::commands::spoiler_cmd` |
| `wm` | `/` | `443` | `watermark_cmd` | `telegram::commands::watermark_cmd` |
| `testcmd` | `/` | `447` | `testcmd_cmd` | `telegram::commands::testcmd_cmd` |
| `autorule` | `/` | `451` | `autorule_cmd` | `telegram::commands::autorule_cmd` |
| `webhook` | `/` | `451` | `webhook_cmd` | `telegram::commands::webhook_cmd` |
| `capfmt` | `/` | `457` | `capfmt_cmd` | `telegram::commands::capfmt_cmd` |
| `cleanname` | `/` | `461` | `cleanname_cmd` | `telegram::commands::cleanname_cmd` |
| `fforward` | `/` | `465` | `fc_forward` | `telegram::commands::fc_forward` |
| `forward` | `/` | `465` | `fc_forward` | `telegram::commands::fc_forward` |
| `airing` | `/` | `475` | `en_airing` | `telegram::commands::en_airing` |
| `anime` | `/` | `479` | `en_anime` | `telegram::commands::en_anime` |
| `setrename` | `/` | `483` | `custom_rename` | `telegram::commands::custom_rename` |
| `name` | `/` | `487` | `auto_rename` | `telegram::commands::auto_rename` |
| `vname` | `/` | `491` | `v_auto_rename` | `telegram::commands::v_auto_rename` |
| `delname` | `/` | `495` | `del_auto_rename` | `telegram::commands::del_auto_rename` |
| `queue` | `/!` | `499` | `listqueue` | `telegram::commands::listqueue` |
| `top` | `/!` | `503` | `promote_queue` | `telegram::commands::promote_queue` |
| `sortq` | `/!` | `507` | `sort_queue` | `telegram::commands::sort_queue` |
| `move` | `/!` | `511` | `move_queue` | `telegram::commands::move_queue` |
| `qplan` | `/` | `515` | `qplan_cmd` | `telegram::commands::qplan_cmd` |
| `qfilter` | `/!` | `519` | `qfilter_cmd` | `telegram::commands::qfilter_cmd` |
| `qbulk` | `/!` | `523` | `qbulk_cmd` | `telegram::commands::qbulk_cmd` |
| `qundo` | `/!` | `527` | `qundo_cmd` | `telegram::commands::qundo_cmd` |
| `qexport` | `/!` | `531` | `qexport_cmd` | `telegram::commands::qexport_cmd` |
| `qimport` | `/!` | `535` | `qimport_cmd` | `telegram::commands::qimport_cmd` |
| `batch` | `/` | `539` | `edit_batch` | `telegram::commands::edit_batch` |
| `gb` | `/` | `539` | `edit_batch` | `telegram::commands::edit_batch` |
| `logs` | `/` | `545` | `getlogs` | `telegram::commands::getlogs` |

### Callback registrations in source order (42)

| Matcher | e_callbacks.py line | V3 |
|---|---|---|
| `'^cancel_download'` | `1417` | `telegram::callbacks::download_button_callback` |
| `'^dl_info'` | `1418` | `telegram::callbacks::v_info` |
| `'^back'` | `1419` | `telegram::callbacks::back` |
| `'^more'` | `1420` | `telegram::callbacks::dl_stat` |
| `'^cancel_upload'` | `1421` | `telegram::callbacks::upload_button_callback` |
| `'^(cancel_turn\|cancel_dl)'` | `1422` | `telegram::callbacks::cancel_turn_callback` |
| `'^stats'` | `1423` | `telegram::callbacks::stats` |
| `'^pres'` | `1424` | `telegram::callbacks::pres` |
| `'^jskip'` | `1425` | `telegram::callbacks::skip_jobs` |
| `'^skip'` | `1426` | `telegram::callbacks::skip` |
| `'^epause'` | `1427` | `telegram::callbacks::epause_callback` |
| `'^eresume'` | `1428` | `telegram::callbacks::eresume_callback` |
| `'^ihelp$'` | `1429` | `telegram::callbacks::ihelp_callback` |
| `'^(?:icommands$\|icmd_)'` | `1430` | `telegram::callbacks::icommands_callback` |
| `'^beck$'` | `1431` | `telegram::callbacks::beck_callback` |
| `'^(?:status\|qpage_)'` | `1432` | `telegram::callbacks::turn_page_callback` |
| `'^preview'` | `1433` | `telegram::callbacks::preview_actions_callback` |
| `'^crfa_'` | `1434` | `telegram::callbacks::crftest_apply_callback` |
| `'^crfd$'` | `1435` | `telegram::callbacks::crftest_dismiss_callback` |
| `'^crfe_'` | `1436` | `telegram::callbacks::estimator_callback` |
| `'^trk_'` | `1437` | `telegram::callbacks::tracks_picker_callback` |
| `'^dsk_'` | `1438` | `telegram::callbacks::disk_tools_callback` |
| `'^rjob_'` | `1439` | `telegram::callbacks::retry_job_callback` |
| `'^fail_'` | `1440` | `telegram::callbacks::failed_jobs_callback` |
| `'^pre_'` | `1441` | `telegram::callbacks::preset_tools_callback` |
| `'^stl_'` | `1442` | `telegram::callbacks::stall_watchdog_callback` |
| `'^cfmy_'` | `1443` | `telegram::callbacks::confirm_yes_callback` |
| `'^cfmn_'` | `1444` | `telegram::callbacks::confirm_no_callback` |
| `'^flex_(?:ab\|q)_'` | `1446` | `telegram::callbacks::flex_tools_callback` |
| `'^cfg_'` | `1449` | `telegram::callbacks::settings_panel_callback` |
| `'^qm_'` | `1450` | `telegram::callbacks::queue_manage_callback` |
| `'^hst_'` | `1451` | `telegram::callbacks::history_stats_callback` |
| `'^ar_(?:apply\|cancel)_'` | `1452` | `telegram::callbacks::autorule_proposal_callback` |
| `'^qv_'` | `1453` | `telegram::callbacks::queue_view_callback` |
| `'^qf_'` | `1454` | `telegram::callbacks::qfilter_actions_callback` |
| `'^dupf_'` | `1455` | `telegram::callbacks::dup_force_enqueue_callback` |
| `'^ytc_'` | `1456` | `telegram::callbacks::yt_collection_callback` |
| `'^web_'` | `1458` | `telegram::callbacks::approval` |
| `'^hlth_'` | `1459` | `telegram::callbacks::health_panel_callback` |
| `'^noop$'` | `1460` | `telegram::callbacks::noop_callback` |
| `'^cbo_'` | `1461` | `telegram::callbacks::overflow_callback_router` |
| `* group 99` | `1464` | `telegram::callbacks::fallback_callback_handler` |

### Button data expressions including dynamic delegates (174)

| Emitter | Template | V3 |
|---|---|---|
| `bot/utils/batch_utils.py:131` | `'preview cancel'` | `telegram::callbacks` |
| `bot/utils/batch_utils.py:132` | `'preview done'` | `telegram::callbacks` |
| `bot/utils/batch_utils.py:133` | `'preview parse'` | `telegram::callbacks` |
| `bot/utils/batch_utils.py:122` | `'preview prev'` | `telegram::callbacks` |
| `bot/utils/batch_utils.py:123` | `'status 🙆'` | `telegram::callbacks` |
| `bot/utils/batch_utils.py:126` | `'preview next'` | `telegram::callbacks` |
| `bot/utils/callback_protocol.py:236` | `f'cfmy_{token}'` | `telegram::callbacks` |
| `bot/utils/callback_protocol.py:237` | `f'cfmn_{token}'` | `telegram::callbacks` |
| `bot/utils/history_utils.py:1267` | `f'hst_w_{k}'` | `telegram::callbacks` |
| `bot/utils/history_utils.py:1274` | `'hst_rec'` | `telegram::callbacks` |
| `bot/utils/history_utils.py:1378` | `'hst_main'` | `telegram::callbacks` |
| `bot/utils/history_utils.py:1379` | `'hst_w_all'` | `telegram::callbacks` |
| `bot/utils/history_utils.py:1380` | `'hst_rec'` | `telegram::callbacks` |
| `bot/utils/history_utils.py:1334` | `f'hst_chart_{win}'` | `telegram::callbacks` |
| `bot/utils/history_utils.py:1459` | `'hst_chart_all'` | `telegram::callbacks` |
| `bot/utils/memory_forensics.py:428` | `'hlth_ref'` | `telegram::callbacks` |
| `bot/utils/msg_utils.py:556` | `cb_data` | `telegram::callbacks` |
| `bot/utils/msg_utils.py:465` | `safe_cb` | `telegram::callbacks` |
| `bot/utils/msg_utils.py:1114` | `safe_cb` | `telegram::callbacks` |
| `bot/utils/msg_utils.py:487` | `safe_cb` | `telegram::callbacks` |
| `bot/utils/preset_utils.py:590` | `'pre_ref'` | `telegram::callbacks` |
| `bot/utils/preset_utils.py:591` | `'pre_x'` | `telegram::callbacks` |
| `bot/utils/preset_utils.py:573` | `f'pre_use_{nm}'` | `telegram::callbacks` |
| `bot/utils/preset_utils.py:578` | `f'pre_ins_{nm}'` | `telegram::callbacks` |
| `bot/utils/preset_utils.py:579` | `f'pre_del_{nm}'` | `telegram::callbacks` |
| `bot/utils/pyro_compat.py:69` | `value` | `telegram::callbacks` |
| `bot/utils/quarantine_utils.py:194` | `f'flex_q_{action}_{target}_{number}_{rev}'` | `telegram::callbacks` |
| `bot/utils/queue_utils.py:789` | `'qm_open_1'` | `telegram::callbacks` |
| `bot/utils/queue_utils.py:791` | `f'qm_open_1_{cur_page}'` | `telegram::callbacks` |
| `bot/utils/queue_utils.py:796` | `f'qpage_{prev_p}'` | `telegram::callbacks` |
| `bot/utils/queue_utils.py:797` | `f'qpage_{cur_page}'` | `telegram::callbacks` |
| `bot/utils/queue_utils.py:798` | `f'qpage_{next_p}'` | `telegram::callbacks` |
| `bot/utils/queue_utils.py:989` | `f'qm_sel_{tok}_{cur_page}'` | `telegram::callbacks` |
| `bot/utils/queue_utils.py:1003` | `'qm_back'` | `telegram::callbacks` |
| `bot/utils/queue_utils.py:1004` | `'qm_close'` | `telegram::callbacks` |
| `bot/utils/queue_utils.py:1053` | `f'qm_top_{tok}_{page}'` | `telegram::callbacks` |
| `bot/utils/queue_utils.py:1054` | `f'qm_pre_{tok}_{page}'` | `telegram::callbacks` |
| `bot/utils/queue_utils.py:1057` | `f'qm_del_{tok}_{page}'` | `telegram::callbacks` |
| `bot/utils/queue_utils.py:1058` | `f'qm_p_{page}'` | `telegram::callbacks` |
| `bot/utils/queue_utils.py:1106` | `cb` | `telegram::callbacks` |
| `bot/utils/queue_utils.py:1113` | `f'qm_setp_{tok}_{page}_-'` | `telegram::callbacks` |
| `bot/utils/queue_utils.py:1114` | `f'qm_sel_{tok}_{page}'` | `telegram::callbacks` |
| `bot/utils/queue_utils.py:998` | `f'qm_p_{prev_p}'` | `telegram::callbacks` |
| `bot/utils/queue_utils.py:999` | `'noop'` | `telegram::callbacks` |
| `bot/utils/queue_utils.py:1000` | `f'qm_p_{next_p}'` | `telegram::callbacks` |
| `bot/utils/queue_utils.py:802` | `f'qpage_{cur_page}'` | `telegram::callbacks` |
| `bot/utils/queue_utils.py:963` | `'qm_back'` | `telegram::callbacks` |
| `bot/utils/queue_utils.py:1090` | `f'qm_sel_{tok}_{page}'` | `telegram::callbacks` |
| `bot/utils/queue_utils.py:809` | `f'qpage_{cur_page}'` | `telegram::callbacks` |
| `bot/utils/telemetry.py:1344` | `'hlth_ref'` | `telegram::callbacks` |
| `bot/utils/track_utils.py:341` | `f'trk_x_{token}'` | `telegram::callbacks` |
| `bot/utils/track_utils.py:312` | `f"trk_t_{token}_{st['index']}"` | `telegram::callbacks` |
| `bot/utils/track_utils.py:326` | `f'trk_p_{token}_{page - 1}'` | `telegram::callbacks` |
| `bot/utils/track_utils.py:328` | `f'trk_p_{token}_{page + 1}'` | `telegram::callbacks` |
| `bot/utils/track_utils.py:333` | `f'trk_m_{token}'` | `telegram::callbacks` |
| `bot/utils/track_utils.py:334` | `f'trk_s_{token}'` | `telegram::callbacks` |
| `bot/utils/track_utils.py:338` | `f'trk_q_{token}'` | `telegram::callbacks` |
| `bot/utils/track_utils.py:340` | `f'trk_q_{token}'` | `telegram::callbacks` |
| `bot/utils/ui_utils.py:288` | `data` | `telegram::callbacks` |
| `bot/utils/ui_utils.py:290` | `data` | `telegram::callbacks` |
| `bot/web/auth.py:124` | `f'web_{action}_{key}'` | `telegram::callbacks` |
| `bot/workers/auto/transcode_delivery.py:541` | `'hst_chart_all'` | `telegram::callbacks` |
| `bot/workers/auto/transcode_delivery.py:546` | `'dsk_tmp'` | `telegram::callbacks` |
| `bot/workers/auto/transcode_delivery.py:544` | `'fail_all'` | `telegram::callbacks` |
| `bot/workers/auto/transcode_delivery.py:550` | `'fail_list'` | `telegram::callbacks` |
| `bot/workers/downloaders/download_metadata.py:7` | `data` | `telegram::callbacks` |
| `bot/workers/downloaders/download_metadata.py:11` | `data` | `telegram::callbacks` |
| `bot/workers/encoders/encode.py:265` | `f'skip{w}'` | `telegram::callbacks` |
| `bot/workers/encoders/encode.py:269` | `f'eresume{w}'` | `telegram::callbacks` |
| `bot/workers/encoders/encode.py:271` | `f'epause{w}'` | `telegram::callbacks` |
| `bot/workers/encoders/encode.py:267` | `f'jskip{w}'` | `telegram::callbacks` |
| `bot/workers/encoders/encode.py:276` | `f'pres{w}'` | `telegram::callbacks` |
| `bot/workers/encoders/encode.py:277` | `'stats0'` | `telegram::callbacks` |
| `bot/workers/encoders/encode.py:278` | `'stats1'` | `telegram::callbacks` |
| `bot/workers/encoders/encode.py:284` | `f'pres{w}'` | `telegram::callbacks` |
| `bot/workers/encoders/encode.py:285` | `'stats2'` | `telegram::callbacks` |
| `bot/workers/encoders/encode.py:287` | `f'skip{w}'` | `telegram::callbacks` |
| `bot/workers/encoders/encode.py:738` | `f'stl_r_{cb_tok}'` | `telegram::callbacks` |
| `bot/workers/encoders/encode.py:739` | `f'stl_s_{cb_tok}'` | `telegram::callbacks` |
| `bot/workers/encoders/encode.py:741` | `f'stl_w_{cb_tok}'` | `telegram::callbacks` |
| `bot/workers/handlers/automation.py:561` | `f'ar_apply_{token}'` | `telegram::callbacks` |
| `bot/workers/handlers/automation.py:562` | `f'ar_cancel_{token}'` | `telegram::callbacks` |
| `bot/workers/handlers/e_callbacks.py:936` | `f'rjob_c_{token}'` | `telegram::callbacks` |
| `bot/workers/handlers/e_callbacks.py:937` | `f'rjob_m_{token}'` | `telegram::callbacks` |
| `bot/workers/handlers/e_callbacks.py:938` | `f'rjob_p_{token}'` | `telegram::callbacks` |
| `bot/workers/handlers/media_tools.py:412` | `'hst_w_all'` | `telegram::callbacks` |
| `bot/workers/handlers/media_tools.py:413` | `'hst_rec'` | `telegram::callbacks` |
| `bot/workers/handlers/media_tools.py:581` | `'dsk_tmp'` | `telegram::callbacks` |
| `bot/workers/handlers/media_tools.py:582` | `'dsk_dl'` | `telegram::callbacks` |
| `bot/workers/handlers/media_tools.py:585` | `'dsk_ref'` | `telegram::callbacks` |
| `bot/workers/handlers/media_tools.py:586` | `'dsk_x'` | `telegram::callbacks` |
| `bot/workers/handlers/media_tools.py:986` | `'fail_retry_trans'` | `telegram::callbacks` |
| `bot/workers/handlers/media_tools.py:989` | `'fail_all'` | `telegram::callbacks` |
| `bot/workers/handlers/media_tools.py:996` | `'fail_clr_perm'` | `telegram::callbacks` |
| `bot/workers/handlers/media_tools.py:999` | `'fail_clr'` | `telegram::callbacks` |
| `bot/workers/handlers/media_tools.py:1005` | `'fail_list'` | `telegram::callbacks` |
| `bot/workers/handlers/media_tools.py:1006` | `'fail_x'` | `telegram::callbacks` |
| `bot/workers/handlers/media_tools.py:437` | `'hst_w_all'` | `telegram::callbacks` |
| `bot/workers/handlers/media_tools.py:438` | `'hst_rec'` | `telegram::callbacks` |
| `bot/workers/handlers/media_trim.py:310` | `f'crfa_{crf_val}'` | `telegram::callbacks` |
| `bot/workers/handlers/media_trim.py:316` | `'crfd'` | `telegram::callbacks` |
| `bot/workers/handlers/media_trim.py:238` | `f'crfe_{tok}_{key}'` | `telegram::callbacks` |
| `bot/workers/handlers/media_trim.py:241` | `f'crfe_{tok}_skip'` | `telegram::callbacks` |
| `bot/workers/handlers/media_trim.py:242` | `'crfd'` | `telegram::callbacks` |
| `bot/workers/handlers/media_trim.py:246` | `'crfd'` | `telegram::callbacks` |
| `bot/workers/handlers/media_visuals.py:523` | `'flex_ab_' + token` | `telegram::callbacks` |
| `bot/workers/handlers/queue_enqueue_handlers.py:529` | `f'ytc_all_{tok}'` | `telegram::callbacks` |
| `bot/workers/handlers/queue_enqueue_handlers.py:538` | `f'ytc_10_{tok}'` | `telegram::callbacks` |
| `bot/workers/handlers/queue_enqueue_handlers.py:541` | `f'ytc_no_{tok}'` | `telegram::callbacks` |
| `bot/workers/handlers/queue_enqueue_handlers.py:1533` | `f'dupf_{tok}'` | `telegram::callbacks` |
| `bot/workers/handlers/queue_enqueue_handlers.py:1631` | `f'dupf_{tok}'` | `telegram::callbacks` |
| `bot/workers/handlers/queue_enqueue_handlers.py:1562` | `f'dupf_{tok}'` | `telegram::callbacks` |
| `bot/workers/handlers/queue_enqueue_handlers.py:1592` | `f'dupf_{tok}'` | `telegram::callbacks` |
| `bot/workers/handlers/queue_views.py:321` | `f'qf_top_{tok}'` | `telegram::callbacks` |
| `bot/workers/handlers/queue_views.py:324` | `f'qf_del_{tok}'` | `telegram::callbacks` |
| `bot/workers/handlers/queue_views.py:475` | `f'qv_top_{token}'` | `telegram::callbacks` |
| `bot/workers/handlers/queue_views.py:476` | `f'qv_del_{token}'` | `telegram::callbacks` |
| `bot/workers/handlers/queue_views.py:427` | `f'qv_open_{name}'` | `telegram::callbacks` |
| `bot/workers/handlers/rebut.py:1302` | `make_callback_data('skip', _id)` | `telegram::callbacks` |
| `bot/workers/handlers/settings.py:715` | `f'cfg_tab_{t}'` | `telegram::callbacks` |
| `bot/workers/handlers/settings.py:598` | `'cfg_i_maintenance_0'` | `telegram::callbacks` |
| `bot/workers/handlers/settings.py:600` | `'cfg_i_video_0'` | `telegram::callbacks` |
| `bot/workers/handlers/settings.py:601` | `'cfg_i_quality_0'` | `telegram::callbacks` |
| `bot/workers/handlers/settings.py:604` | `'cfg_i_queue_0'` | `telegram::callbacks` |
| `bot/workers/handlers/settings.py:605` | `'cfg_i_profiles_0'` | `telegram::callbacks` |
| `bot/workers/handlers/settings.py:693` | `'cfg_tab_pipeline'` | `telegram::callbacks` |
| `bot/workers/handlers/settings.py:694` | `'cfg_close'` | `telegram::callbacks` |
| `bot/workers/handlers/settings.py:882` | `'cfg_close'` | `telegram::callbacks` |
| `bot/workers/handlers/settings.py:744` | `'cfg_tog_quiet_pipeline'` | `telegram::callbacks` |
| `bot/workers/handlers/settings.py:745` | `'cfg_tog_remux_pipeline'` | `telegram::callbacks` |
| `bot/workers/handlers/settings.py:748` | `'cfg_tog_hwfb_pipeline'` | `telegram::callbacks` |
| `bot/workers/handlers/settings.py:749` | `'cfg_tog_wm_pipeline'` | `telegram::callbacks` |
| `bot/workers/handlers/settings.py:752` | `'cfg_stp_nightpre_pipeline'` | `telegram::callbacks` |
| `bot/workers/handlers/settings.py:753` | `'cfg_stp_nightwin_pipeline'` | `telegram::callbacks` |
| `bot/workers/handlers/settings.py:652` | `'cfg_profile_' + name` | `telegram::callbacks` |
| `bot/workers/handlers/settings.py:686` | `f'cfg_i_{group}_{n}'` | `telegram::callbacks` |
| `bot/workers/handlers/settings.py:773` | `'cfg_tog_sample_media'` | `telegram::callbacks` |
| `bot/workers/handlers/settings.py:774` | `'cfg_tog_sheet_media'` | `telegram::callbacks` |
| `bot/workers/handlers/settings.py:777` | `'cfg_stp_screensrc_media'` | `telegram::callbacks` |
| `bot/workers/handlers/settings.py:778` | `'cfg_stp_sheetsrc_media'` | `telegram::callbacks` |
| `bot/workers/handlers/settings.py:781` | `'cfg_tog_spoiler_media'` | `telegram::callbacks` |
| `bot/workers/handlers/settings.py:782` | `'cfg_tog_sthumb_media'` | `telegram::callbacks` |
| `bot/workers/handlers/settings.py:785` | `'cfg_tog_reusevar_media'` | `telegram::callbacks` |
| `bot/workers/handlers/settings.py:786` | `'cfg_tog_cleanmeta_media'` | `telegram::callbacks` |
| `bot/workers/handlers/settings.py:787` | `'cfg_stp_smartaudio_media'` | `telegram::callbacks` |
| `bot/workers/handlers/settings.py:677` | `f'cfg_cycle_{page}_{key}'` | `telegram::callbacks` |
| `bot/workers/handlers/settings.py:798` | `'cfg_tog_split2g_uploads'` | `telegram::callbacks` |
| `bot/workers/handlers/settings.py:799` | `'cfg_stp_targets_uploads'` | `telegram::callbacks` |
| `bot/workers/handlers/settings.py:820` | `'cfg_tog_bloat_guards'` | `telegram::callbacks` |
| `bot/workers/handlers/settings.py:821` | `'cfg_stp_largerout_guards'` | `telegram::callbacks` |
| `bot/workers/handlers/settings.py:824` | `'cfg_stp_acrf_guards'` | `telegram::callbacks` |
| `bot/workers/handlers/settings.py:825` | `'cfg_stp_stall_guards'` | `telegram::callbacks` |
| `bot/workers/handlers/settings.py:828` | `'cfg_stp_disk_guards'` | `telegram::callbacks` |
| `bot/workers/handlers/settings.py:852` | `'cfg_tog_cachedl_perf'` | `telegram::callbacks` |
| `bot/workers/handlers/settings.py:853` | `'cfg_tog_uav_perf'` | `telegram::callbacks` |
| `bot/workers/handlers/settings.py:856` | `'cfg_stp_nice_perf'` | `telegram::callbacks` |
| `bot/workers/handlers/settings.py:857` | `'cfg_stp_cooldown_perf'` | `telegram::callbacks` |
| `bot/workers/handlers/settings.py:860` | `'cfg_stp_gfconc_perf'` | `telegram::callbacks` |
| `bot/workers/handlers/settings.py:861` | `'cfg_tog_aimd_perf'` | `telegram::callbacks` |
| `bot/workers/handlers/settings.py:864` | `'cfg_tog_cgtune_perf'` | `telegram::callbacks` |
| `bot/workers/handlers/settings.py:865` | `'cfg_stp_pfmax_perf'` | `telegram::callbacks` |
| `bot/workers/handlers/settings.py:868` | `'cfg_stp_hdr_perf'` | `telegram::callbacks` |
| `bot/workers/handlers/settings.py:869` | `'cfg_tog_autocrop_perf'` | `telegram::callbacks` |
| `bot/workers/handlers/settings.py:873` | `'cfg_tog_overlap_perf'` | `telegram::callbacks` |
| `bot/workers/handlers/stuff.py:247` | `'ihelp'` | `telegram::callbacks` |
| `bot/workers/handlers/stuff.py:311` | `'beck'` | `telegram::callbacks` |
| `bot/workers/handlers/stuff.py:558` | `'icmd_queue'` | `telegram::callbacks` |
| `bot/workers/handlers/stuff.py:559` | `'icmd_media'` | `telegram::callbacks` |
| `bot/workers/handlers/stuff.py:562` | `'icmd_config'` | `telegram::callbacks` |
| `bot/workers/handlers/stuff.py:563` | `'icmd_admin'` | `telegram::callbacks` |
| `bot/workers/handlers/stuff.py:566` | `'icmd_all'` | `telegram::callbacks` |
| `bot/workers/handlers/stuff.py:567` | `'ihelp'` | `telegram::callbacks` |
| `bot/workers/handlers/stuff.py:310` | `'icommands'` | `telegram::callbacks` |
| `bot/workers/uploaders/upload.py:743` | `self.callback_data` | `telegram::callbacks` |

### HTTP surface including implicit HEAD (154)

| Method | Pattern | V2 handler | V3 |
|---|---|---|---|
| `POST` | `/login/request_code` | `request_code` | `web::request_code` |
| `POST` | `/login/otp` | `login` | `web::login` |
| `HEAD` | `/login/poll` | `poll` | `web::poll` |
| `GET` | `/login/poll` | `poll` | `web::poll` |
| `POST` | `/login/poll` | `poll` | `web::poll` |
| `POST` | `/api/auth/telegram` | `telegram_login` | `web::telegram_login` |
| `HEAD` | `/api/auth/sessions` | `list_sessions` | `web::list_sessions` |
| `GET` | `/api/auth/sessions` | `list_sessions` | `web::list_sessions` |
| `POST` | `/api/auth/revoke` | `revoke` | `web::revoke` |
| `HEAD` | `/api/media/{kind:stream\|thumb}/{history_id}` | `telegram` | `web::telegram` |
| `GET` | `/api/media/{kind:stream\|thumb}/{history_id}` | `telegram` | `web::telegram` |
| `HEAD` | `/api/encode/preview` | `preview` | `web::preview` |
| `GET` | `/api/encode/preview` | `preview` | `web::preview` |
| `HEAD` | `/api/encode/compare` | `compare` | `web::compare` |
| `GET` | `/api/encode/compare` | `compare` | `web::compare` |
| `POST` | `/api/queue/upload_aux` | `upload_aux` | `web::upload_aux` |
| `HEAD` | `/healthz` | `health` | `web::health` |
| `GET` | `/healthz` | `health` | `web::health` |
| `POST` | `/login` | `login` | `web::login` |
| `POST` | `/logout` | `logout` | `web::logout` |
| `POST` | `/api/backup/restore` | `restore` | `web::restore` |
| `HEAD` | `/api/backup/download` | `backup_download` | `web::backup_download` |
| `GET` | `/api/backup/download` | `backup_download` | `web::backup_download` |
| `HEAD` | `/api/history/export` | `history_export` | `web::history_export` |
| `GET` | `/api/history/export` | `history_export` | `web::history_export` |
| `HEAD` | `/api/stream` | `stream` | `web::stream` |
| `GET` | `/api/stream` | `stream` | `web::stream` |
| `HEAD` | `/` | `asset` | `web::asset` |
| `GET` | `/` | `asset` | `web::asset` |
| `HEAD` | `/login` | `asset` | `web::asset` |
| `GET` | `/login` | `asset` | `web::asset` |
| `HEAD` | `/login.css` | `asset` | `web::asset` |
| `GET` | `/login.css` | `asset` | `web::asset` |
| `HEAD` | `/login.js` | `asset` | `web::asset` |
| `GET` | `/login.js` | `asset` | `web::asset` |
| `HEAD` | `/manifest.webmanifest` | `asset` | `web::asset` |
| `GET` | `/manifest.webmanifest` | `asset` | `web::asset` |
| `HEAD` | `/icon.svg` | `asset` | `web::asset` |
| `GET` | `/icon.svg` | `asset` | `web::asset` |
| `HEAD` | `/app.js` | `asset` | `web::asset` |
| `GET` | `/app.js` | `asset` | `web::asset` |
| `HEAD` | `/app.css` | `asset` | `web::asset` |
| `GET` | `/app.css` | `asset` | `web::asset` |
| `HEAD` | `/sw.js` | `pwa_sw` | `web::pwa_sw` |
| `GET` | `/sw.js` | `pwa_sw` | `web::pwa_sw` |
| `HEAD` | `/icon-192.png` | `pwa_icon` | `web::pwa_icon` |
| `GET` | `/icon-192.png` | `pwa_icon` | `web::pwa_icon` |
| `HEAD` | `/icon-512.png` | `pwa_icon` | `web::pwa_icon` |
| `GET` | `/icon-512.png` | `pwa_icon` | `web::pwa_icon` |
| `HEAD` | `/js/{module_path:.*}` | `js_module` | `web::js_module` |
| `GET` | `/js/{module_path:.*}` | `js_module` | `web::js_module` |
| `HEAD` | `/api/wrapped.png` | `wrapped_png` | `web::wrapped_png` |
| `GET` | `/api/wrapped.png` | `wrapped_png` | `web::wrapped_png` |
| `HEAD` | `/api/history/storyboard/{history_id}` | `history_storyboard` | `web::history_storyboard` |
| `GET` | `/api/history/storyboard/{history_id}` | `history_storyboard` | `web::history_storyboard` |
| `POST` | `/api/history/tags` | `mutation` | `web::mutation` |
| `HEAD` | `/api/overview` | `read` | `web::read` |
| `GET` | `/api/overview` | `read` | `web::read` |
| `HEAD` | `/api/analytics` | `read` | `web::read` |
| `GET` | `/api/analytics` | `read` | `web::read` |
| `HEAD` | `/api/webhooks` | `read` | `web::read` |
| `GET` | `/api/webhooks` | `read` | `web::read` |
| `HEAD` | `/api/alerts` | `read` | `web::read` |
| `GET` | `/api/alerts` | `read` | `web::read` |
| `HEAD` | `/api/timelines` | `read` | `web::read` |
| `GET` | `/api/timelines` | `read` | `web::read` |
| `HEAD` | `/api/adaptive` | `read` | `web::read` |
| `GET` | `/api/adaptive` | `read` | `web::read` |
| `HEAD` | `/api/workflows` | `read` | `web::read` |
| `GET` | `/api/workflows` | `read` | `web::read` |
| `HEAD` | `/api/keys` | `read` | `web::read` |
| `GET` | `/api/keys` | `read` | `web::read` |
| `HEAD` | `/api/wrapped` | `read` | `web::read` |
| `GET` | `/api/wrapped` | `read` | `web::read` |
| `HEAD` | `/api/queue` | `read` | `web::read` |
| `GET` | `/api/queue` | `read` | `web::read` |
| `HEAD` | `/api/queue/inspect` | `read` | `web::read` |
| `GET` | `/api/queue/inspect` | `read` | `web::read` |
| `HEAD` | `/api/history` | `read` | `web::read` |
| `GET` | `/api/history` | `read` | `web::read` |
| `HEAD` | `/api/history/tags` | `read` | `web::read` |
| `GET` | `/api/history/tags` | `read` | `web::read` |
| `HEAD` | `/api/presets` | `read` | `web::read` |
| `GET` | `/api/presets` | `read` | `web::read` |
| `HEAD` | `/api/autorules` | `read` | `web::read` |
| `GET` | `/api/autorules` | `read` | `web::read` |
| `HEAD` | `/api/rss` | `read` | `web::read` |
| `GET` | `/api/rss` | `read` | `web::read` |
| `HEAD` | `/api/quarantine` | `read` | `web::read` |
| `GET` | `/api/quarantine` | `read` | `web::read` |
| `HEAD` | `/api/ops` | `read` | `web::read` |
| `GET` | `/api/ops` | `read` | `web::read` |
| `HEAD` | `/api/ops/host_health` | `read` | `web::read` |
| `GET` | `/api/ops/host_health` | `read` | `web::read` |
| `HEAD` | `/api/ops/memory` | `read` | `web::read` |
| `GET` | `/api/ops/memory` | `read` | `web::read` |
| `HEAD` | `/api/settings` | `read` | `web::read` |
| `GET` | `/api/settings` | `read` | `web::read` |
| `POST` | `/api/webhooks/save` | `mutation` | `web::mutation` |
| `POST` | `/api/webhooks/test` | `mutation` | `web::mutation` |
| `POST` | `/api/webhooks/delete` | `mutation` | `web::mutation` |
| `POST` | `/api/alerts/save` | `mutation` | `web::mutation` |
| `POST` | `/api/alerts/test` | `mutation` | `web::mutation` |
| `POST` | `/api/alerts/delete` | `mutation` | `web::mutation` |
| `POST` | `/api/timelines/replay` | `mutation` | `web::mutation` |
| `POST` | `/api/adaptive/decide` | `mutation` | `web::mutation` |
| `POST` | `/api/studio/plan` | `mutation` | `web::mutation` |
| `POST` | `/api/workflows/save` | `mutation` | `web::mutation` |
| `POST` | `/api/workflows/delete` | `mutation` | `web::mutation` |
| `POST` | `/api/workflows/dry_run` | `mutation` | `web::mutation` |
| `POST` | `/api/keys/create` | `mutation` | `web::mutation` |
| `POST` | `/api/keys/revoke` | `mutation` | `web::mutation` |
| `POST` | `/api/encode/pause` | `mutation` | `web::mutation` |
| `POST` | `/api/encode/resume` | `mutation` | `web::mutation` |
| `POST` | `/api/encode/cancel` | `mutation` | `web::mutation` |
| `POST` | `/api/queue/probe_url` | `mutation` | `web::mutation` |
| `POST` | `/api/queue/sort` | `mutation` | `web::mutation` |
| `POST` | `/api/queue/dedup` | `mutation` | `web::mutation` |
| `POST` | `/api/ops/host_health/reset` | `mutation` | `web::mutation` |
| `POST` | `/api/queue/bulk_remove` | `mutation` | `web::mutation` |
| `POST` | `/api/queue/bulk` | `mutation` | `web::mutation` |
| `POST` | `/api/queue/pause` | `mutation` | `web::mutation` |
| `POST` | `/api/queue/pause_after_current` | `mutation` | `web::mutation` |
| `POST` | `/api/queue/drain` | `mutation` | `web::mutation` |
| `POST` | `/api/queue/resume` | `mutation` | `web::mutation` |
| `POST` | `/api/queue/promote` | `mutation` | `web::mutation` |
| `POST` | `/api/queue/move` | `mutation` | `web::mutation` |
| `POST` | `/api/queue/preset` | `mutation` | `web::mutation` |
| `POST` | `/api/queue/configure` | `mutation` | `web::mutation` |
| `POST` | `/api/queue/remove` | `mutation` | `web::mutation` |
| `POST` | `/api/queue/clear_idle` | `mutation` | `web::mutation` |
| `POST` | `/api/queue/enqueue` | `mutation` | `web::mutation` |
| `POST` | `/api/queue/enqueue_bulk` | `mutation` | `web::mutation` |
| `POST` | `/api/presets/activate` | `mutation` | `web::mutation` |
| `POST` | `/api/presets/save` | `mutation` | `web::mutation` |
| `POST` | `/api/presets/delete` | `mutation` | `web::mutation` |
| `POST` | `/api/autorules/add` | `mutation` | `web::mutation` |
| `POST` | `/api/autorules/delete` | `mutation` | `web::mutation` |
| `POST` | `/api/rss/add` | `mutation` | `web::mutation` |
| `POST` | `/api/rss/delete` | `mutation` | `web::mutation` |
| `POST` | `/api/rss/toggle` | `mutation` | `web::mutation` |
| `POST` | `/api/rss/check` | `mutation` | `web::mutation` |
| `POST` | `/api/quarantine/replay` | `mutation` | `web::mutation` |
| `POST` | `/api/quarantine/clear` | `mutation` | `web::mutation` |
| `POST` | `/api/quarantine/replay_all` | `mutation` | `web::mutation` |
| `POST` | `/api/quarantine/clear_all` | `mutation` | `web::mutation` |
| `POST` | `/api/ops/clear_errors` | `mutation` | `web::mutation` |
| `POST` | `/api/ops/clear_logs` | `mutation` | `web::mutation` |
| `POST` | `/api/ops/cleanup` | `mutation` | `web::mutation` |
| `POST` | `/api/ops/memory/reclaim` | `mutation` | `web::mutation` |
| `POST` | `/api/ops/tracemalloc` | `mutation` | `web::mutation` |
| `POST` | `/api/settings` | `mutation` | `web::mutation` |
| `POST` | `/api/settings/profile` | `mutation` | `web::mutation` |
| `POST` | `/api/settings/nsfw-test` | `mutation` | `web::mutation` |

### Dashboard and Mini App (11)

| View | Label | V3 |
|---|---|---|
| `overview` | `Overview` | `ui::overview` |
| `live` | `Live Preview` | `ui::live` |
| `queue` | `Queue` | `ui::queue` |
| `presets` | `Presets` | `ui::presets` |
| `autorules` | `Autorules` | `ui::autorules` |
| `rss` | `RSS` | `ui::rss` |
| `history` | `Analytics` | `ui::history` |
| `quarantine` | `Quarantine` | `ui::quarantine` |
| `ops` | `Operations` | `ui::ops` |
| `settings` | `Settings` | `ui::settings` |
| `login` | `OTP and approval` | `ui::login` |

### Browser modules and assets (29)

| File | V3 |
|---|---|
| `bot/web/app.css` | `ui::app.css` |
| `bot/web/app.js` | `ui::app.js` |
| `bot/web/icon-192.png` | `ui::icon-192.png` |
| `bot/web/icon-512.png` | `ui::icon-512.png` |
| `bot/web/icon.svg` | `ui::icon.svg` |
| `bot/web/index.html` | `ui::index.html` |
| `bot/web/js/api.js` | `ui::js::api.js` |
| `bot/web/js/charts.js` | `ui::js::charts.js` |
| `bot/web/js/router.js` | `ui::js::router.js` |
| `bot/web/js/store.js` | `ui::js::store.js` |
| `bot/web/js/ui.js` | `ui::js::ui.js` |
| `bot/web/js/views/cockpit.js` | `ui::js::views::cockpit.js` |
| `bot/web/js/views/history.js` | `ui::js::views::history.js` |
| `bot/web/js/views/history_media.js` | `ui::js::views::history_media.js` |
| `bot/web/js/views/ops.js` | `ui::js::views::ops.js` |
| `bot/web/js/views/overview.js` | `ui::js::views::overview.js` |
| `bot/web/js/views/queue.js` | `ui::js::views::queue.js` |
| `bot/web/js/views/queue_controls.js` | `ui::js::views::queue_controls.js` |
| `bot/web/js/views/queue_job.js` | `ui::js::views::queue_job.js` |
| `bot/web/js/views/rss.js` | `ui::js::views::rss.js` |
| `bot/web/js/views/settings.js` | `ui::js::views::settings.js` |
| `bot/web/js/views/studio.js` | `ui::js::views::studio.js` |
| `bot/web/js/views/studio_compare.js` | `ui::js::views::studio_compare.js` |
| `bot/web/js/views/workflows.js` | `ui::js::views::workflows.js` |
| `bot/web/login.css` | `ui::login.css` |
| `bot/web/login.html` | `ui::login.html` |
| `bot/web/login.js` | `ui::login.js` |
| `bot/web/manifest.webmanifest` | `ui::manifest.webmanifest` |
| `bot/web/sw.js` | `ui::sw.js` |

### Local extractor classes (18)

| Class | Source | V3 |
|---|---|---|
| `PixeldrainIE` | `bot/utils/engine_adapters.py:1186` | `extract::engine_adapters` |
| `PixeldrainListIE` | `bot/utils/engine_adapters.py:1242` | `extract::engine_adapters` |
| `CoomerKemonoPostIE` | `bot/utils/engine_adapters.py:1387` | `extract::engine_adapters` |
| `CoomerKemonoProfileIE` | `bot/utils/engine_adapters.py:1474` | `extract::engine_adapters` |
| `MediaFireIE` | `bot/utils/engine_adapters.py:1595` | `extract::engine_adapters` |
| `ChibisafeAlbumIE` | `bot/utils/engine_adapters.py:1707` | `extract::engine_adapters` |
| `SendvidIE` | `bot/utils/engine_adapters.py:1817` | `extract::engine_adapters` |
| `TurboCrIE` | `bot/utils/engine_adapters.py:1876` | `extract::engine_adapters` |
| `KvsHtml5AdapterIE` | `bot/utils/engine_adapters.py:1943` | `extract::engine_adapters` |
| `PmvHavenIE` | `bot/utils/engine_adapters.py:2354` | `extract::engine_adapters` |
| `PmvHavenCollectionIE` | `bot/utils/engine_adapters.py:2508` | `extract::engine_adapters` |
| `RexPornIE` | `bot/utils/engine_adapters.py:2690` | `extract::engine_adapters` |
| `GofileIE` | `bot/utils/filehost_extractors.py:446` | `extract::filehost_extractors` |
| `FilesterIE` | `bot/utils/filehost_extractors.py:764` | `extract::filehost_extractors` |
| `BunkrAlbumIE` | `bot/utils/filehost_extractors.py:853` | `extract::filehost_extractors` |
| `BunkrIE` | `bot/utils/filehost_extractors.py:910` | `extract::filehost_extractors` |
| `BalbumsIE` | `bot/utils/filehost_extractors.py:1181` | `extract::filehost_extractors` |
| `PornHubProfileIE` | `bot/utils/pornhub_extractor.py:460` | `extract::pornhub_extractor` |

### SQLite physical tables (2)

Owner `storage::wal`

`stores` `records`


### SQLite stores after bootstrap (18)

Owner `storage::wal::stores`

`adaptive_calibration` `alerts_hub` `api_keys` `batches` `cus_rename` `history` `history_manual_tags` `job_timelines` `memory_blackbox` `overrides`

`queue` `queue_meta` `rss` `thumb` `users` `web_sessions` `webhooks` `workflows`


### MongoDB queue fields (3)

Owner `storage::mongo::queue`

`queue` `batches` `queue_meta`


### MongoDB users fields (1)

Owner `storage::mongo::users`

`t_users`


### MongoDB code fields (5)

Owner `storage::mongo::code`

`ffmpeg` `ffmpeg2` `ffmpeg3` `ffmpeg4` `mux_args`


### MongoDB rss fields (1)

Owner `storage::mongo::rss`

`rss`


### MongoDB filter fields (21)

Owner `storage::mongo::filter`

`adaptive_calibration` `alerts_hub` `api_keys` `autoname` `autorules` `cus_rename` `failed_jobs` `filter` `history` `history_manual_tags`

`job_timelines` `memory_blackbox` `presets` `quarantine` `settings` `thumb` `watermark` `web_sessions` `webhooks` `window`

`workflows`


### Environment, sample, build and child keys (203)

Owner `config::env`

`ADAPTIVE_CRF_MODE` `ALLOW_ACTION` `ALWAYS_DEPLOY_LATEST` `ALWAYS_UPDATE_PY_REQ` `API_HASH` `APP_ID` `ARIA2_DL_TIMEOUT` `ARIA2_PORT` `AUTOSUB_BACKEND` `AUTOSUB_LOW_RAM_MODEL`

`AUTOSUB_LOW_RAM_STAGED_VAD` `AUTOSUB_MAX_DURATION` `AUTOSUB_MEMORY_MIB` `AUTOSUB_MODEL` `AUTOSUB_MODEL_REV` `AUTOSUB_TINY_MODEL_REV` `AUTOSUB_ULTRA_MODEL` `AUTOSUB_ULTRA_VAD_MODEL` `AUTOSUB_ULTRA_WHISPER_CLI` `AUTOSUB_VAD_MODEL`

`AUTOSUB_WHISPER_CLI` `AUTO_CGROUP_TUNE` `AUTO_CONTENT_TUNE` `AUTO_CROP` `AUTO_SAMPLE` `AUTO_SAMPLE_ARGS` `AUTO_SAMPLE_MIN_DURATION` `AUTO_SHEET` `AUTO_SPLIT_2GB` `BLOAT_GUARD`

`BOT_TOKEN` `CACHE_DL` `CACHE_DL_MAX_ITEMS` `CAP_DECO` `CLEAN_METADATA` `CMD_SUFFIX` `COMPATIBILITY_MODE` `CONTENT_COMPLEXITY_SAMPLE` `CUSTOM_RENAME` `C_LINK`

`DAILY_DIGEST_TIME` `DATABASE_URL` `DBNAME` `DEV` `DISK_MIN_FREE_GB` `DISPLAY_TIMEZONE` `DL_STUFF` `DUMP_CHANNEL` `DUMP_LEECH` `DYNO`

`ENCODER` `ENCODE_SHM_ENABLED` `ENCODE_SHM_MAX_MB` `ENCODE_WINDOW` `ENC_NSFW_MODEL_PATH` `ENC_NSFW_THOROUGH_MODEL_PATH` `EXTENDED_CAPTIONS` `FBANNER` `FCHANNEL` `FCHANNEL_STAT`

`FCODEC` `FFMPEG` `FFMPEG2` `FFMPEG3` `FFMPEG4` `FFMPEG_BUILD_PREFIX` `FFMPEG_NICE` `FFMPEG_RELEASE_TAG` `FFMPEG_SHA256_64` `FFMPEG_SHA256_ARM64`

`FFMPEG_VERSION` `FILENAME_AS_CAPTION` `FINISHED_PROGRESS_STR` `FLOOD_SLEEP_THRESHOLD` `FSTICKER` `HDR_MODE` `HW_SW_FALLBACK` `INTER_JOB_COOLDOWN_SEC` `LARGER_OUTPUT_POLICY` `LOCK_ON_STARTUP`

`LOGS_IN_CHANNEL` `LOG_CHANNEL` `LOG_LEVEL` `LOG_VERBOSE` `MALLOC_ARENA_MAX` `MALLOC_MMAP_THRESHOLD_` `MALLOC_TRIM_THRESHOLD_` `MAX_CONCURRENT_TRANSMISSIONS` `MAX_HISTORY_RECORDS` `MAX_OUTPUT_RATIO`

`MI_IN_CAPTION` `MKL_NUM_THREADS` `MUX_ARGS` `NIGHT_PRESET_NAME` `NIGHT_WINDOW` `NO_BANNER` `NO_TEMP_PM` `NUMEXPR_NUM_THREADS` `OMP_NUM_THREADS` `OPENBLAS_NUM_THREADS`

`OVR` `OWNER` `PIPELINE_OVERLAP` `PIP_DISABLE_PIP_VERSION_CHECK` `PIP_NO_CACHE_DIR` `PODI` `PORT` `PROGRESS_DEDUPLICATE` `PROGRESS_DROP_STALE_UPDATES` `PROGRESS_FORCE_FINAL_UPDATE`

`PROGRESS_INITIAL_DELAY` `PROGRESS_MIN_PERCENT_DIFF` `PROGRESS_UPDATE_INTERVAL` `PYTHONDONTWRITEBYTECODE` `PYTHONUNBUFFERED` `QBIT_DL_TIMEOUT` `QBIT_PORT` `QBIT_PORT2` `QBIT_TIMEOUT` `QUEUE_SCHEDULER`

`QUIET_DASHBOARD` `QUIET_MODE` `RAILWAY_ENVIRONMENT` `RAILWAY_PROJECT_ID` `RAILWAY_PUBLIC_DOMAIN` `RAILWAY_SERVICE_ID` `RELEASER` `REPORT_FAILED` `REPORT_FAILED_DL` `REPORT_FAILED_ENC`

`REUSE_EXACT_VARIANT` `RSS_CHAT` `RSS_DELAY` `RSS_DIRECT` `SHOW_FINISH_CLOCK` `SMART_AUDIO_POLICY` `SMART_REMUX_IF_MATCH` `SMART_REMUX_MAX_HEIGHT` `SMART_REMUX_MAX_KBPS` `SMART_SKIP_AV1_BPPF`

`SMART_SKIP_CROSS_CODEC` `SMART_SKIP_EFFICIENT` `SMART_SKIP_H264_BPPF` `SMART_SKIP_HEVC_BPPF` `SMART_SKIP_MIN_SAVINGS_PCT` `SMART_THUMB` `STALL_TIMEOUT_SEC` `TELEGRAM_CONTROL_BURST_LIMIT` `TELEGRAM_CONTROL_JITTER` `TELEGRAM_CONTROL_MIN_INTERVAL`

`TELEGRAM_DOWNLOAD_CONCURRENCY` `TELEGRAM_GETFILE_ADAPTIVE` `TELEGRAM_GETFILE_CONCURRENCY` `TELEGRAM_GETFILE_IDLE_DECAY_SECONDS` `TELEGRAM_GETFILE_MAX_INTERVAL` `TELEGRAM_GETFILE_MIN_INTERVAL` `TELEGRAM_GETFILE_RECOVERY_STREAK` `TELEGRAM_MESSAGE_EDIT_MIN_INTERVAL` `TELEGRAM_MIN_REQUEST_INTERVAL` `TELEGRAM_PROGRESS_MIN_INTERVAL`

`TELEGRAM_REQUEST_JITTER` `TELEGRAM_UPLOAD_CONCURRENCY` `TELEGRAPH_API` `TELEGRAPH_AUTHOR` `TEMP_USERS` `TERM` `TG_DL_CLIENT` `TG_UL_CLIENT` `THUMBNAIL` `TRUSTED_PROXIES`

`TURBO_API_KEY` `TURBO_FOLDER_ID` `TURBO_FOLDER_NAME` `TZ` `UN_FINISHED_PROGRESS_STR` `UPLOAD_AS_VIDEO` `UPLOAD_MODE` `UPLOAD_TARGETS` `UPLOAD_VIDEO_AS_SPOILER` `UPSTREAM_BRANCH`

`UPSTREAM_REPO` `USE_ANILIST` `USE_CAPTION` `WEB_DASHBOARD_ENABLED` `WEB_DASHBOARD_PORT` `WEB_DASHBOARD_TOKEN` `WHISPER_CPP_REV` `WHISPER_TINY_GGML_REV` `WHISPER_VAD_REV` `WORKERS`

`WZGRAM_MEDIA_SESSION_IDLE_TIMEOUT` `WZGRAM_PEER_CACHE` `WZGRAM_UPLOAD_POOL_BOT` `WZGRAM_UPLOAD_RATE_BOT` `YTDLP_BUFFER_SIZE` `YTDLP_COOKIES_FILE` `YTDLP_EXTRA_HEADERS` `YTDLP_HTTP_CHUNK_SIZE` `YTDLP_RANGE_CONNECTIONS` `YTDLP_RANGE_THRESHOLD_BYTES`

`YTDLP_REFERER` `YTDLP_STALL_TIMEOUT_S` `YTDLP_USER_AGENT`


### Initialized Config attributes (145)

Owner `config::schema`

`ADAPTIVE_CRF_MODE` `ADL_TIMEOUT` `ALLOW_ACTION` `ALWAYS_DEPLOY_LATEST` `API_HASH` `APP_ID` `ARIA2_PORT` `AUTO_CGROUP_TUNE` `AUTO_CONTENT_TUNE` `AUTO_CROP`

`AUTO_SAMPLE` `AUTO_SAMPLE_ARGS` `AUTO_SAMPLE_MIN_DURATION` `AUTO_SHEET` `AUTO_SPLIT_2GB` `BLOAT_GUARD` `BOT_TOKEN` `CACHE_DL` `CACHE_DL_MAX_ITEMS` `CAP_DECO`

`CLEAN_METADATA` `CMD_SUFFIX` `COMP_MODE` `CONTENT_COMPLEXITY_SAMPLE` `CUSTOM_RENAME` `C_LINK` `DAILY_DIGEST_TIME` `DATABASE_URL` `DBNAME` `DEV`

`DISK_MIN_FREE_GB` `DISPLAY_TIMEZONE` `DL_STUFF` `DUMP_CHANNEL` `DUMP_LEECH` `DYNO` `ENCODER` `ENCODE_SHM_ENABLED` `ENCODE_SHM_MAX_MB` `ENCODE_WINDOW`

`EXT_CAP` `FBANNER` `FCHANNEL` `FCHANNEL_STAT` `FCODEC` `FFMPEG` `FFMPEG2` `FFMPEG3` `FFMPEG4` `FFMPEG_NICE`

`FINISHED_PROGRESS_STR` `FL_CAP` `FSTICKER` `FS_THRESHOLD` `HDR_MODE` `HW_SW_FALLBACK` `INTER_JOB_COOLDOWN_SEC` `IS_RAILWAY` `LARGER_OUTPUT_POLICY` `LOCK_ON_STARTUP`

`LOGS_IN_CHANNEL` `LOG_CHANNEL` `LOG_LEVEL` `LOG_VERBOSE` `MAX_CONCURRENT_TRANSMISSIONS` `MAX_HISTORY_RECORDS` `MAX_OUTPUT_RATIO` `MI_CAP` `MUX_ARGS` `NIGHT_PRESET_NAME`

`NIGHT_WINDOW` `NO_BANNER` `NO_TEMP_PM` `OVR` `OWNER` `PAUSE_ON_DL_INFO` `PIPELINE_OVERLAP` `PROGRESS_DEDUPLICATE` `PROGRESS_DROP_STALE_UPDATES` `PROGRESS_FORCE_FINAL_UPDATE`

`PROGRESS_INITIAL_DELAY` `PROGRESS_MIN_PERCENT_DIFF` `PROGRESS_UPDATE_INTERVAL` `QBIT_PORT` `QBIT_PORT2` `QBIT_TIMEOUT` `QDL_TIMEOUT` `QUEUE_SCHEDULER` `QUIET_DASHBOARD` `QUIET_MODE`

`RELEASER` `REPORT_FAILED` `REPORT_FAILED_DL` `REPORT_FAILED_ENC` `REUSE_EXACT_VARIANT` `RSS_CHAT` `RSS_DELAY` `RSS_DIRECT` `SHOW_FINISH_CLOCK` `SMART_AUDIO_POLICY`

`SMART_REMUX_IF_MATCH` `SMART_REMUX_MAX_HEIGHT` `SMART_REMUX_MAX_KBPS` `SMART_SKIP_AV1_BPPF` `SMART_SKIP_CROSS_CODEC` `SMART_SKIP_EFFICIENT` `SMART_SKIP_H264_BPPF` `SMART_SKIP_HEVC_BPPF` `SMART_SKIP_MIN_SAVINGS_PCT` `SMART_THUMB`

`STALL_TIMEOUT_SEC` `TELEGRAM_CONTROL_BURST_LIMIT` `TELEGRAM_CONTROL_JITTER` `TELEGRAM_CONTROL_MIN_INTERVAL` `TELEGRAM_DOWNLOAD_CONCURRENCY` `TELEGRAM_GETFILE_ADAPTIVE` `TELEGRAM_GETFILE_CONCURRENCY` `TELEGRAM_GETFILE_MAX_INTERVAL` `TELEGRAM_GETFILE_MIN_INTERVAL` `TELEGRAM_GETFILE_RECOVERY_STREAK`

`TELEGRAM_MESSAGE_EDIT_MIN_INTERVAL` `TELEGRAM_MIN_REQUEST_INTERVAL` `TELEGRAM_PROGRESS_MIN_INTERVAL` `TELEGRAM_REQUEST_JITTER` `TELEGRAM_UPLOAD_CONCURRENCY` `TELEGRAPH_API` `TELEGRAPH_AUTHOR` `TEMP_USER` `TG_DL_CLIENT` `TG_UL_CLIENT`

`THUMB` `TURBO_API_KEY` `TURBO_FOLDER_ID` `TURBO_FOLDER_NAME` `UAV` `UN_FINISHED_PROGRESS_STR` `UPLOAD_MODE` `UPLOAD_TARGETS` `USE_ANILIST` `USE_CAPTION`

`UVS` `WEB_DASHBOARD_ENABLED` `WEB_DASHBOARD_PORT` `WEB_DASHBOARD_TOKEN` `WORKERS`


### Runtime settings and intelligence defaults (139)

Owner `config::settings`

`adaptive_crf_mode` `adaptive_min_ssim_floor` `adaptive_per_title_mode` `adaptive_probe_slices` `alerts_hub_enabled` `anilist_video_cover` `anomaly_alerts_enabled` `audio_lang_filter` `auto_backup_enabled` `auto_backup_interval_hours`

`auto_cgroup_tune` `auto_content_tune` `auto_crop` `auto_deinterlace` `auto_edge_trim` `auto_quality_check` `auto_quality_retry` `auto_rotation_fix` `auto_sample` `auto_sample_min_duration`

`auto_sheet` `auto_split_2gb` `auto_visual_diff` `bloat_guard` `cache_dl` `cache_dl_max_items` `caption_template` `chapter_skip_frames` `classifier_overrides` `classifier_visual_probe`

`clean_filename_enabled` `clean_metadata` `contact_sheet_source` `content_classifier_mode` `content_complexity_sample` `day_night_heavy_mb` `day_night_size_split` `digest_time` `disk_min_free_gb` `edge_trim_max_pct`

`ffmpeg_nice` `getfile_adaptive` `getfile_concurrency` `hd_photo_mode` `hd_video_cover` `hdr_mode` `hw_sw_fallback` `inter_job_cooldown_sec` `job_timeline_enabled` `larger_output_policy`

`low_bitrate_1080p_kbps` `low_bitrate_480p_kbps` `low_bitrate_4k_kbps` `low_bitrate_720p_kbps` `low_bitrate_codecs` `max_output_ratio` `min_ssim_threshold` `night_preset_name` `night_window` `nsfw_visual_mode`

`oom_codec_fallback` `orphan_cleanup_interval_hours` `pipeline_overlap` `post_encode_sanity_gate` `prefetch_max_ram_pct` `preserve_color_tags` `quality_guard_enabled` `quality_max_retries` `quality_min_crf` `quality_retry_crf_step`

`quality_ssim_threshold` `quarantine_max_failures` `queue_dedup_dur_tol_sec` `queue_dedup_enabled` `queue_dedup_scope` `queue_dedup_size_tol_pct` `queue_scheduler` `quick_wins_fairness_streak` `quick_wins_first` `quick_wins_max_mb`

`quiet_dashboard` `quiet_mode` `rbac_enabled` `reuse_exact_variant` `sample_crf_max_delta` `sample_crf_min_delta` `sample_crf_min_duration` `sample_crf_profile` `sample_crf_tuner` `sampling_min_free_ram_mb`

`sanity_duration_tol_pct` `screenshot_source` `series_grouping_enabled` `smart_audio_mode` `smart_audio_policy` `smart_auto_thumb_enabled` `smart_fps_cap` `smart_fps_max` `smart_frame_avoid_black` `smart_low_bitrate_bypass`

`smart_remux` `smart_skip_av1_bppf` `smart_skip_cross_codec` `smart_skip_efficient` `smart_skip_h264_bppf` `smart_skip_hevc_bppf` `smart_skip_min_savings_pct` `smart_thumb` `spoiler_mode` `stall_timeout_sec`

`storyboard_enabled` `stream_faststart_gop` `studio_auto_chapters` `studio_auto_sub_mode` `studio_denoise_preset` `studio_dialogue_boost_downmix` `studio_hdr_tonemap_mode` `studio_loudness_profile` `studio_track_hygiene` `subtitle_hygiene`

`subtitle_lang_filter` `telegram_webapp_enabled` `track_policy` `upload_as_video` `upload_targets` `use_anilist` `use_caption` `version2` `visual_diff_delivery` `visual_diff_frames`

`visual_diff_hd` `visual_diff_log_channel` `visual_diff_spoiler` `visual_restore` `workflow_engine_enabled` `wrapped_report_enabled` `ytdlp_concurrent_fragments` `ytdlp_default_quality` `ytdlp_max_playlist_items`


### Module and worker stage crosswalk including helper symbols (197)

| V2 module | V3 owner | Symbols within owner |
|---|---|---|
| `bot/__init__.py` | `__init__` | `_LoopBoundLock, get_tgp_client, _LazyTelegraphProxy, __getattr__, __init__, _get, __aenter__, __aexit__, acquire, release, locked, owned_by_current_task, __setattr__, __delattr__` |
| `bot/__main__.py` | `__main__` | `connect, command, register_handlers, main, on_command, _, web_login, dashboard_launch, wrapped_report_cmd, thumbnail, register, dispatch` |
| `bot/config.py` | `config::schema` | `is_railway_environment, Config, Runtime_Config, __init__` |
| `bot/fun/__init__.py` | `fun::__init__` | `module data` |
| `bot/fun/emojis.py` | `fun::emojis` | `enmoji, enmoji2, enhearts` |
| `bot/fun/quips.py` | `fun::quips` | `enquip, enquip2, enquip3, enquip4` |
| `bot/fun/quotes.py` | `fun::quotes` | `__getattr__, enquotes` |
| `bot/fun/stuff.py` | `fun::stuff` | `module data` |
| `bot/others/__init__.py` | `others::__init__` | `module data` |
| `bot/others/exceptions.py` | `others::exceptions` | `AlreadyDl, ArgumentParserError, OldMessage` |
| `bot/others/shibboleth.py` | `others::shibboleth` | `nothing_here` |
| `bot/startup/__init__.py` | `startup::__init__` | `module data` |
| `bot/startup/after.py` | `startup::after` | `_find_queue_worker_tasks, onrestart, onstart, on_termination, finish_drain, maybe_complete_pause_after_current, set_pause_after_current, something, register_bot_commands, _start_visual_model_warmup, prune_duplicate_queue_on_boot, on_startup, _await_queue_tasks, _stop_stage2_and_stage3, _send_goodbye, _stop_client, _close_http_pool, _flush_state` |
| `bot/startup/before.py` | `startup::before` | `_detect_container_or_railway, download_env_thumb_if_needed, load_db, load_mongo_media_os_stores, EnTimer, __init__, start, timer, new_timer, pause_indefinitely, stop_timer` |
| `bot/utils/__init__.py` | `services::__init__` | `module data` |
| `bot/utils/adaptive_brain.py` | `services::adaptive_brain` | `get_mode, is_enabled, _bucket_part, bucket_key, _ensure_loaded_locked, reset_memory, EncodeDecision, _finite_measure, _calibration_stats, load_historical_priors, _get_calibration_entry, probe_complexity, decide, record_actual_outcome, calibration_snapshot, to_dict` |
| `bot/utils/alerts_hub.py` | `services::alerts_hub` | `is_enabled, reset_memory, _validate_cooldown_sec, _coerce_runtime_cooldown, _prune_cooldowns, _record_sent, _load_locked, load, snapshot, loaded_snapshot, _mask_target, change, format_payload, dispatch_rule, detect_conditions, evaluate_and_notify` |
| `bot/utils/analytics_utils.py` | `services::analytics_utils` | `number, _category, _measured_sizes, is_completed_record, _measure_row, _RankTally, _summarize_values, _summary, _sorted_tallies, _rank, rank_presets, _records, analytics, recommend, __init__, add, summary` |
| `bot/utils/ani_utils.py` | `services::ani_utils` | `clear_ani_cache, get_ani_cache_stats, fetch_anilist_hd_poster, get_ani_info, get_cus_tag, get_file_tag, _safe_format_template, _sanitize_parsed_name, custom_rename, get_flag, filter_name, conconvert, _extract_multipart_token, _preserve_multipart_token, _norm_anitopy_field, _normalize_season, _normalize_title_for_match, _is_valid_anilist_match, parse, dynamicthumb, custcap, simplecap, qparse, qparse_t, f_post, make_it_rw, anime_arch, airing_anim` |
| `bot/utils/audio_utils.py` | `services::audio_utils` | `_norm_channel_filter, _parse_finite_float, _parse_norm_target_lufs, parse_norm_flag, parse_loudness_json, build_loudnorm_filter, _local_loudness_identity, analyze_loudness, single_direct_audio_map, _detect_audio_cmd_state, _find_audio_fc_pad, _insert_into_audio_filter_complex, inject_af_filter, apply_loudnorm_to_ffmpeg_cmd, NormOptions, parse_norm_args, build_standalone_norm_argv, normalize_audio_remux, format_loudness_report_html, normalize_smart_audio_policy, parse_smart_audio_flag, _norm_audio_codec_name, _extract_audio_stream_bps, _simple_implicit_audio_stream, _resolve_mapped_audio_streams, output_needs_audio, apply_smart_audio_policy, _stream_kbps_and_channels, optimize_audio_args, make_filter` |
| `bot/utils/autorule_utils.py` | `services::autorule_utils` | `_compile_autorule_regex, _norm_codec_token, _norm_lang_token, _fmt_clean_num, parse_size_bytes, parse_duration_seconds, _split_arrow, _split_rule_tokens, _parse_bool_action, _norm_op, parse_autorule_spec, format_rule_summary, rule_has_probe_matchers, _normalize_loaded_rule, load_autorules, save_autorules, add_autorule, AutoruleRevisionConflict, delete_autorule, clear_autorules, _compare_num, _matches_enqueue_conditions, extract_profile_autorule_fields, _matches_probe_conditions, evaluate_autorules, apply_autorule_actions_to_meta, extract_forward_chat_id, extract_message_autorule_context, format_autorule_list_html, format_autorule_test_html, preview_autorule_impact, autorule_revision, apply_autorule_proposal` |
| `bot/utils/autosub_utils.py` | `services::autosub_utils` | `normalize_auto_sub_mode, resolve_effective_auto_sub_mode, has_audio_stream, resolve_auto_sub_profile, resolve_stt_config, _select_stt_profile, _build_transcribe_argv, _log_stage_memory, _output_index, _count_mapped_subtitle_streams, build_softsub_mux_args, softsub_output_tag_status, record_softsub_output_tag, build_hardsub_burn_filter, generate_auto_sub_srt, _is_nonempty_file, _is_regular_file, cleanup_autosub_dir, valid_number, create_workspace, finish_workspace, _check` |
| `bot/utils/backup_utils.py` | `services::backup_utils` | `_json_safe, _encode_qid, _is_valid_qid_atom, _decode_and_validate_qid, _decode_qid, _sanitize_queue_entry, _restore_queue_entry, sanitize_queue_snapshot, _sanitize_batch_entry, _decode_batch_record, _load_autorules_raw, _save_autorules_raw, _load_presets_raw, _sanitize_failed_jobs, _export_subtitles, _decode_subtitles, _restore_subtitles, _remove_created, build_backup_payload, serialize_backup_json, iter_backup_bytes, write_backup_file, list_pre_clear_backups, get_latest_pre_clear_backup, save_pre_clear_backup, _ValidatedBackup, validate_backup_payload, _restore_presets, _autorule_semantic_key, _restore_autorules, restore_backup_payload, format_backup_export_caption, format_backup_restore_html, _config_undo, change_config, change_config_locked, _collect_subtitle_preview_warnings, _preview_diff, preview_portable_backup, restore_portable_backup, _warn, undo, counts, jobs, _rollback_queue_state_locked, _apply_config_stores, _commit_config` |
| `bot/utils/batch_utils.py` | `services::batch_utils` | `clean_batch, _valid_file_id, get_preview_msg, preview_actions, batch_preview, get_batch_list, get_downloadable_batch, retry_needs_batch_selection, mark_file_as_done` |
| `bot/utils/bot_commands.py` | `services::bot_commands` | `CommandSpec, validate_bot_commands, build_bot_commands, specs_for_category` |
| `bot/utils/bot_utils.py` | `services::bot_utils` | `add_temp_user, bot_is_paused, u_cancelled, enc_canceller, get_f, get_bqueue, get_preview, get_previewer, get_queue, get_pause_status, get_aria2, get_var, get_v, if_queued, track_background_task, cancel_background_tasks, _prune_stale_pause_leases, has_active_pause_lease, acquire_pause_lease, release_pause_lease_now, release_pause_lease, pause, rm_pause, rm_temp_user, Qbit_c, Encode_info, Encode_job, _has_nonempty_file, safe_read_text, _atomic_write_impl, atomic_write_text, atomic_write_chunks, atomic_write_bytes, my_decorator, is_magnet, is_url, replace_proxy, check_cmds, gfn, string_escape, list_to_str, txt_to_str, is_audio_file, is_subtitle_file, is_video_file, is_supported_file, get_readable_file_size, _read_bounded_text, get_html, create_api_token, _request_token, ensure_token, post_to_tgph, get_filename, split_text, code, decode, value_check, stdr, time_formatter, TimeFormatter, ts, hbs, _crc32_sync, crc32, get_codecs, get_codec, auto_rename, text_filter, _read_filters, sync_to_async, _on_done, __init__, __str__, reset, Jobs, jobs, complete, done, get_pending, get_pending_index, get_pending_pos, pending, capture_snapshots, get_template, patch_parse, check_cmd` |
| `bot/utils/callback_protocol.py` | `services::callback_protocol` | `register_job_token, resolve_job_token, make_callback_data, validate_callback_data, resolve_callback_data, _prune_expired_confirmations, create_confirmation_token, pop_confirmation_token, build_confirm_keyboard, normalize_callback_data, extract_callback_identity, _utf16_len, _truncate_callback_text, safe_callback_answer, register_nav_panel_owner, resolve_nav_panel_owner, safe_display_name` |
| `bot/utils/caption_template.py` | `services::caption_template` | `TemplateSyntaxError, template_has_part_tag, clamp_caption_utf16, _parse_template_ast, _validate_telegram_html, _validate_html_branch_balance, _flatten_nodes_for_html_check, validate_caption_template, _eval_nodes, _strip_empty_omission_brackets, _cleanup_line_omissions, render_caption_template, _codec_family, _strip_dots_preserving_decimals, clean_filename, _normalize_res_label, _normalize_vcodec_label, _normalize_acodec_label, _caption_positive_int, _caption_positive_seconds, _format_media_duration, _raw_track_language, _format_track_langs, format_track_badges, build_caption_context, _hold, _collect_badges` |
| `bot/utils/compare_utils.py` | `services::compare_utils` | `reset_compare_state, record_compare_pair, lookup_compare_source, set_pending_compare_source, pop_pending_compare_source, check_libvmaf_available, parse_ssim_stderr, parse_psnr_stderr, parse_vmaf_stderr, compute_compare_timestamps, _default_libvmaf_threads, _is_permanent_libvmaf_error, build_metrics_filtergraph, build_metrics_argv, _extract_single_frame_png, _load_compare_font, quality_verdict_label, _format_psnr_val, _aligned_compare_crop, _composite_compare_overlay, render_compare_png, _mean_finite, run_quality_comparison, format_compare_caption_html, _parse_sar_ratio, _assemble` |
| `bot/utils/content_classifier.py` | `services::content_classifier` | `normalize, _nsfw_text, _explicit_age_marker, _tag_map, _nsfw_fields, _is_nsfw, validate_overrides, classify, detect, category_command` |
| `bot/utils/content_profiler.py` | `services::content_profiler` | `ContentProfile, positive, profile_source, sample_motion, estimate_savings, decide, apply` |
| `bot/utils/convex_hull.py` | `services::convex_hull` | `is_enabled, normalize_content_class, resolution_tier, HullPoint, compute_pareto_hull, estimate_point_quality, evaluate_hull_candidates, to_dict` |
| `bot/utils/db_utils.py` | `services::db_utils` | `_get_db_write_lock, _next_write_seq, _publish_pending_write, _pickle_fields, _plain_queue_scalar, _plain_queue_pair, _plain_queue_row, _queue_snapshot, _settle_local_worker, _save_local, _has_unhydrated_mongo_keys, save2db, _ack_snapshot, QueueWriteUnknown, SettledCancellation, _reconciled, _write_mongo_shielded, save2db_queue_and_batches, _PickleSizeSink, _pickle_size, _trim_history_for_mongo, save2db2, _get_mongo_store_io_lock, reserve_mongo_store_seq, is_latest_mongo_store_seq, _flush_single_mongo_store, _schedule_state_store_mirror_task, is_mongo_store_active, read_mongo_store, mirror_state_stores, buffered_config_write, schedule_mongo_mirror, _MirrorState, _start_mirror, mongo_mirror_status, flush_mongo_mirrors, save_thumb_store, delete_thumb_store, export_portable_backup, import_portable_backup, capture, __init__, write, _clear_pending, _run, write_latest, done` |
| `bot/utils/deployment_revision.py` | `services::deployment_revision` | `Revision, _sha, _branch, read_revision, runtime_revision, label` |
| `bot/utils/download_utils.py` | `services::download_utils` | `download_atomic, startup_downloads, create_temp` |
| `bot/utils/encode_ram_governor.py` | `services::encode_ram_governor` | `Sample, normalize, LaunchPlan, plan_launch, RuntimeHooks, _position, FileAdvice, EncodeRamGovernor, pressure, memory_stressed, low, minimum, __init__, apply, transition, release, tick, run` |
| `bot/utils/encode_ram_state.py` | `services::encode_ram_state` | `record_oom, cooldown, snapshot, overlap_state` |
| `bot/utils/encode_staging.py` | `services::encode_staging` | `_tmpfs_available, sweep_staging, _staging_headroom, _stage, maybe_stage_input_to_shm` |
| `bot/utils/engine_adapters.py` | `extract::engine_adapters` | `_scrub, _check_js_wall, _check_login_or_paywall, _ext_from_name, _is_video_name, _parse_iso_timestamp, _http_status, _unescape_html_url, _kvs_decode_stdlib, decode_kvs_url, _extract_balanced_obj, _strip_js_named_blocks, _Html5MediaParser, _is_preview_media_url, _is_ad_media_url, _extract_height_from_url_path, _extract_height_from_label, _safe_height_int, _extract_html5_or_kvs_detail, _extract_html5_or_kvs_with_ssrf, extract_html5_or_kvs_sources, _expand_manifest_formats, PixeldrainIE, PixeldrainListIE, _canonical_archive_host, _archive_video_attachments, _archive_item_id, CoomerKemonoPostIE, CoomerKemonoProfileIE, MediaFireIE, _ChibisafeAlbumParser, ChibisafeAlbumIE, SendvidIE, TurboCrIE, _match_kvs_fallback_host, KvsHtml5AdapterIE, _validate_public_http_url, is_generic_fallback_eligible, _read_bounded_response, _decode_html_bytes, extract_generic_kvs_html5, _safe_pos_int, _parse_pmvhaven_duration, _pmvhaven_video_url, _pmvhaven_entry, PmvHavenIE, PmvHavenCollectionIE, RexPornIE, register_engine_adapters, __init__, handle_starttag, handle_endtag, handle_data, _add, _scan_kvs_block, _scan_player_config_chunk, _effective_ua, _real_extract, _parse_api_album, suitable, _build_item` |
| `bot/utils/ffmpeg_errors.py` | `services::ffmpeg_errors` | `diagnose` |
| `bot/utils/file_io.py` | `services::file_io` | `advise_clean_file_cache, read_size_limited_file, await_worker_completion, file_io, temporary_directory, create_folder` |
| `bot/utils/filehost_extractors.py` | `extract::filehost_extractors` | `_scrub_secret_text, _clear_gofile_cache, _ext_from_name, _is_video_file, _extract_gofile_salt, compute_gofile_wt, _parse_bunkr_date, decrypt_bunkr_vs_url, _append_query_params, _unescape_js_string, is_bunkr_album_url, _BunkrAlbumParser, _parse_bunkr_album_page, parse_bunkr_album_html, GofileIE, FilesterIE, BunkrAlbumIE, BunkrIE, _BalbumsListingParser, parse_balbums_listing_html, BalbumsIE, register_filehost_extractors, __init__, _start_card, handle_starttag, handle_endtag, handle_data, _effective_ua, _existing_cookie_token, _get_guest_token, _get_wt_salt, _fetch_content, _collect_videos, _file_info_dict, _real_extract, _request_token, _resolve_signed_cdn, _resolve_vs_api, _check_wall, _extract_live_api` |
| `bot/utils/frame_selection.py` | `services::frame_selection` | `_lazy_pil, __getattr__, _chapter_time, _parse_video_chapters, _read_chapter_json, extract_video_chapters, get_excluded_chapter_ranges, timestamp_in_excluded_chapters, filter_timestamps_by_chapters, plan_chapter_safe_timestamps, format_chapters_token, luminance, select_frame, _score_thumbnail_frame, _save_telegram_jpeg, _pick_and_save_best_frame, _smart_thumbnail_timestamps, select_smart_thumbnail` |
| `bot/utils/history_utils.py` | `services::history_utils` | `resolve_max_history_records, get_max_history_records, _normalize_day_key, parse_history_timestamp, day_key_for_timestamp, prune_daily_history, _merge_day_totals, _backfill_daily_history, _reconcile_daily_history, _snapshot_history, retained_history_records_snapshot, history_hud_snapshot, history_records_for_dedup, history_records_snapshot, dashboard_history_snapshot, res_bucket_for_height, make_speed_ewma_key, _get_history_lock, _coerce_nonneg_int, _parse_finite_float, _coerce_nonneg_float, _empty_lifetime_records, _update_lifetime_records_for_job, _normalize_speed_ewma, ensure_history_dict, _record_completed_media_timeline, _persist_history_change, record_encode_history, _get_history_mapping_fast, lookup_seen_unique_id, _speed_codec, _matching_speed_values, _bucket_prediction, bucket_seconds, lookup_speed_ewma_rtf, _hbs0, format_storage_change_html, compute_speed_averages, estimate_job_seconds, clear_encode_history, format_history_report, normalize_stats_window, _reported_sizes, _reported_float, is_completed_history_record, _encode_timing, average_encode_speed, compute_history_analytics, format_history_stats_report, _fmt_record_date, _lifetime_report_snapshot, format_history_records_report, render_history_chart, compute_queue_runway, compute_recipe_fingerprint, lookup_exact_variant_receipt, search_history, _merge_legacy_day, encode_finish, _font` |
| `bot/utils/host_circuit_breaker.py` | `services::host_circuit_breaker` | `_Host, HostCircuitBreaker, mirrors, _failure, with_mirrors, __init__, _prune, admit, record, reset, snapshot` |
| `bot/utils/host_telemetry.py` | `services::host_telemetry` | `normalize_host, _clean_nonneg_float, _clean_token, record_download_event, clear_host_telemetry, get_host_health_snapshot` |
| `bot/utils/http_pool.py` | `services::http_pool` | `get_http_session, close_http_session` |
| `bot/utils/intel_settings.py` | `services::intel_settings` | `get_runtime_flag, get_runtime_media_setting, media_output_policy, snapshot, validate, next_value` |
| `bot/utils/job_timeline.py` | `services::job_timeline` | `is_enabled, hash_ffmpeg_args, _clean_float, _clean_int, _trim_store_locked, _normalize_loaded_row, _ensure_loaded_locked, reset_memory, _history_links, _copy_timeline_meta, record_event, _snapshot_rows_locked, _persist_rows, _persist_locked, flush, get_timeline, list_timelines, build_replay_spec, snapshot` |
| `bot/utils/journal_utils.py` | `services::journal_utils` | `serialize_queue_id, make_template_hash, _stat_file, _read_journal, _write_journal, _identity_mismatches, _saved_pass_index, record_checkpoint, _matches_stat, load_valid_checkpoint, get_completed_passes, clear_checkpoint, prune_orphaned_checkpoints, get_protected_journal_paths, CheckpointDeferred, probe_checkpoint_media, verify_checkpoint_integrity, _downgrade_downloaded, probe, finite_time, _load_orig, valid` |
| `bot/utils/local_db_utils.py` | `services::local_db_utils` | `snapshot_paths, init_local_db, close_local_db, _get_state_status, mark_store_unhydrated, mark_store_hydrated, is_store_unhydrated, read_store, _commit, _restore_state, is_deleted_override_sentinel, is_local_thumb_deleted, clear_local_thumb_deleted, restore_thumb_from_payload, _get_file_lock, _atomic_pickle_dump, load_local_db, save2db_lcl, save_queue_and_batches_lcl, save2db_lcl2, _rollback_if_latest` |
| `bot/utils/log_console.py` | `services::log_console` | `RailwayConsoleFormatter, make_console_handler, format` |
| `bot/utils/log_utils.py` | `services::log_utils` | `scrub_log_secrets, _ErrorRingHandler, _LiveLogRingHandler, _SecretScrubFilter, install_log_scrub_filter, _install_error_ring_handler, get_recent_error_logs, clear_error_ring, get_live_log_seq, get_recent_live_logs, clear_live_log_ring, format_error_ring_html, get_logger_from_caller, _format_log_trace, group_logger, log, logger, __init__, emit, filter` |
| `bot/utils/media_naming.py` | `services::media_naming` | `decode_semicolon_html_entities, strip_site_branding_suffix, truncate_utf8_bytes, _strip_media_ext, _guard_windows_reserved, _normalize_ext, is_garbage_title, sanitize_title_stem, sanitize_explicit_rename, parse_content_disposition_filename, _humanize_slug, _is_opaque_id_segment, extract_url_slug_title, _canonical_site_label, extract_site_and_video_id, disambiguate_filename, derive_provisional_filename, is_provisional_name, resolve_hydrated_filename` |
| `bot/utils/media_profile.py` | `services::media_profile` | `_cache_weight, _drop_cached_profile, _remember_profile, _ProbeSlot, source_trim_offset, _cache_key, _weigh_current_profile, invalidate_media_profile, clear_media_profile_cache, parse_ffprobe_payload, cached_media_profile, probe_media_profile, _probe_media_uncached, _probe_delayed_matroska_pictures, _recommend_preset_for_inspection, _format_inspection_html, build_media_inspection, build_queue_meta_inspection, inspect_local_media, __init__, _parse_fps_fraction, _infer_bit_depth, _norm_track_list, packets, parse` |
| `bot/utils/media_registry.py` | `services::media_registry` | `HostPolicy, _strip_host, _suffix_lookup, _suffix_in_set, host_matches, strip_common_subdomains, canonicalize_mirror_host, normalize_url_scheme, normalize_media_url, canonicalize_dedup_url, dedup_url_key, canonical_extractor_name, looks_like_collection_url, is_direct_video_url, is_manifest_url, is_known_extractor_url, classify_host_tier, get_host_policy, looks_like_html_or_error_page, looks_like_media_magic, looks_like_image_magic, classify_media_error` |
| `bot/utils/media_report_store.py` | `services::media_report_store` | `read_media_store` |
| `bot/utils/media_sampling.py` | `services::media_sampling` | `run, _run_probe_process, _idet_counts, _idet_decision, interlaced, _idet_identity, idet, edge, edges, display_frame_scale, frame, sample, crf_delta, compare_presets, span, _load_rgb, operation` |
| `bot/utils/media_studio_pipeline.py` | `services::media_studio_pipeline` | `StudioPlan, _validate_streams, _channel_count, build_audio_hygiene_args, build_subtitle_hygiene_args, build_studio_plan, to_ffmpeg_args, to_dict` |
| `bot/utils/media_timing.py` | `services::media_timing` | `_parse_pos_float, _parse_duration_any, _tagged_duration, container_format_duration, stream_timeline_extent, _primary_picture, visual_track_duration, visual_track_start_offset, visual_track_seek_window, measured_picture_span, expected_picture_duration, check_picture_duration` |
| `bot/utils/memory_forensics.py` | `services::memory_forensics` | `_cancel_tm_timer_locked, _stop_tracemalloc_locked, _auto_stop_tracemalloc, start_tracemalloc, snapshot_tracemalloc, stop_tracemalloc, tracemalloc_status, _persist_blackbox_snapshot, get_persisted_blackbox, record_blackbox_sample, collect_python_container_counts, collect_memory_diagnostics, render_health_mem_card, _mb` |
| `bot/utils/msg_utils.py` | `services::msg_utils` | `_to_valid_id, extract_chat_id, extract_message_id, extract_client, _unwrap_button_layers, _extract_button_to_dict, _extract_button_style_extra, _extract_button_payload, _resolve_pyro_button_style_value, _build_pyro_inline_button, convert_buttons_to_pyrogram, _write_file, _is_valid_user_token, user_is_allowed, user_is_owner, user_is_dev, pm_is_allowed, temp_is_allowed, turn, wait_for_turn, waiting_for_turn, clean_old_message, try_delete, get_cached, valid_range, enpause, get_expanded_chats, send_rss, avoid_flood, edit_message, _coerce_telethon_icon_id, convert_buttons_to_telethon, edit_progress_message, ThrowingArgumentParser, line_split, get_args, _extract_pyro_context_kwargs, pyro_unquoted_send, reply_message, bc_msg, report_encode_status, report_failed_download, msg_sleep_delete, get_message_from_link, enquoter, event_handler, _async_delete, _dl_identity, _dl_is_ready, _tracked_direct_completion, _try_promote_ready, _stage_file_stat, _getfile_chunks_snapshot, _dl_heartbeat_snapshot, _safe_status_edit, error, _clamped_err_html, _send_error_document` |
| `bot/utils/nsfw_visual.py` | `services::nsfw_visual` | `ModelUnavailable, WorkerMemoryPressure, scan_status, _plan, _valid_scores, _positive_score, _headroom, _retry_headroom, _bounded_number, _stop_group, _read_worker_stdout, _reap_worker, _worker_site_roots, _worker_environment, _run_worker, _prepare_model_cache, _has_active_encoders, warm_visual_model, _acquire_media_slot, _ProbeBusy, _probe_while_idle, probe_runtime, visual_score, __init__, outcome, record, numeric, attempt, shared_runtime_import_failure, cooldown` |
| `bot/utils/nsfw_visual_worker.py` | `services::nsfw_visual_worker` | `_valid_model, _model_path, _decode_frame, _frame_signature, _coverage_order, _extract, ModelUnavailable, InferenceFailed, _score_frames, _restore_worker_site_roots, _scores, _failure_details, _allocation_failure, _import_details, _setup_failure_details, _prepare_only, main` |
| `bot/utils/os_utils.py` | `services::os_utils` | `_lazy_pil, __getattr__, enshell, is_running, info, bashrun, p_dl, check_ext, s_remove, async_rmtree, parse_dl, kill_process, qclean, _clean_workspace, _graceful_restart_drain, _exec_bot_process, updater, read_n_to_last_line, read_last_n_lines, _is_log_record_line, read_filtered_log_lines, summarize_log_file, _dir_size_bytes, disk_usage_metrics, separate_media_volumes, get_disk_guard_status, check_disk_guard_fast, _remove_fs_entry, _owned, cleanup_safe_temp_files, clean_inactive_workspace_dirs, _parse_positive_float, sanitize_filename, safe_resolve_under, safe_join_under, get_stream_duration, get_video_metadata, get_candidate_thumbnail_timestamps, is_image_blank_or_black, _shell_quote_arg, _helper_ffmpeg_threads, _wrap_helper_ffmpeg_priority, _score_thumbnail_frame, get_smart_thumbnail_timestamps, _record_thumb_timestamp, pop_last_thumbnail_timestamp, get_hd_photo_mode, _normalize_telegram_jpeg, prepare_hd_photo, prepare_hd_canvas, _prepare_hd_jpeg, _cached_thumbnail_window, select_best_video_thumbnail, get_video_thumbnail, resize_thumbnail_file, prepare_thumbnail, _probe_image_dimensions, prepare_hd_video_cover, get_stream_info, pos_in_stm, dir_exists, x_or_66, re_x, file_exists, validate_input_file, validate_output_file, _parse_tag_duration, get_file_duration, size_of, _read_stdout, _read_stderr, track_image, release_image, create_thumbnail_dir, extract_at, publish, _pil_resize, extract` |
| `bot/utils/persistence_compat.py` | `services::persistence_compat` | `attach_compat_setstate, patch_str_compat, CompatUnpickler, safe_pickle_loads, safe_pickle_load, normalize_queue_item, normalize_queue_dict, normalize_batch_queue_dict, _normalize_qid_key, normalize_queue_meta_dict, _compat_setstate, find_class` |
| `bot/utils/pornhub_extractor.py` | `extract::pornhub_extractor` | `_extract_viewkey, canonicalize_pornhub_video_url, _parse_duration_seconds, _is_excluded_attrs, _clean_profile_title, _append_or_replace_query, _http_error_status, _http_retry_after, _PornHubListingParser, parse_pornhub_listing_html, PornHubProfileIE, register_pornhub_extractor, __init__, _ctx, _record_anchor, _flush_card, handle_starttag, handle_endtag, handle_data, _effective_ua, _set_age_cookies, _download_webpage_polite, _collect_tab_entries, _real_extract` |
| `bot/utils/preprocess_studio.py` | `services::preprocess_studio` | `is_enabled, clear_ffmpeg_filter_cache, detect_ffmpeg_filters, PreprocessPlan, build_tonemap_filter, build_denoise_filter, build_deinterlace_filter, _validate_scale_dim, validate_scale_filter, plan_preprocessing, detect_chapter_points, render_ffmetadata_chapters, vf_string, to_dict` |
| `bot/utils/preset_utils.py` | `services::preset_utils` | `normalize_preset_name, summarize_preset_command, _cached_preset_summary, _summarize_preset_command, _preset_timestamp, _read_raw_store, _write_raw_store, _preset_view, _catalog_names, _projection_identity, _dashboard_projection_locked, list_preset_names, find_matching_preset_name, load_presets, get_preset, validate_preset_command, save_preset, delete_preset, get_active_ffmpeg_command, persist_override, PresetChangedError, activate_preset, resolve_job_preset_command, resolve_night_preset_override, build_presets_view, validate_ffmpeg_template, _is_filter_flag, _is_metadata_flag, _has_unsafe_shell_syntax, _check_unsafe_ffmpeg_template_tokens, write` |
| `bot/utils/preview_sources.py` | `services::preview_sources` | `PreviewSources, resolve_preview_sources, can_share_frames, sheet_metadata, screenshot_duration` |
| `bot/utils/probe_memory.py` | `services::probe_memory` | `run_watched_probe` |
| `bot/utils/process_lifecycle.py` | `services::process_lifecycle` | `spawn_child, _group, _signal, reap_child, create, finish` |
| `bot/utils/public_http.py` | `services::public_http` | `_origin_tuple, _strip_sensitive_headers, PublicResolver, request, resolve` |
| `bot/utils/pyro_compat.py` | `services::pyro_compat` | `FloodWaitError, Button, _id, _options, PyroTeleCompatClient, PyroEventAdapter, __init__, _get_style, _make, inline, url, switch_inline, loop, is_connected, disconnect, wrap, send_message, edit_message, get_messages, send_file, download_media, delete_messages, get_me, get_entity, get_reply_message, reply, respond, edit, delete, get_sender, get_chat, pin, unpin` |
| `bot/utils/quality_utils.py` | `services::quality_utils` | `sanity, _comparison_window, metrics, measure_and_retry, min_ssim_guard, send_strip, visual, send, _save_canvas` |
| `bot/utils/quarantine_utils.py` | `services::quarantine_utils` | `key, validate, load, commit, record, success, record_success, error_group, held_rows, revision, panel, panel_action, command, _command_locked, button` |
| `bot/utils/queue_intel.py` | `services::queue_intel` | `clean, _positive, duplicate, series, night, choose, daily_totals, hud, _forecast_rates, forecast, matches, row_meta, mark, rate` |
| `bot/utils/queue_query.py` | `services::queue_query` | `parse_size_bytes, _is_nullable_ast, _leading_atoms, _ast_has_redos, compile_safe_regex, _target_spec_bytes, parse_queue_filter, queue_item_size_bytes, _item_matches_clause, match_queue_items, record_completed_qid, get_completed_qids_since_snapshot, _cancel_undo_expiry, _expire_undo_snapshot, _schedule_undo_expiry, save_queue_undo_snapshot, clear_undo_snapshot_on_pressure, peek_queue_undo_snapshot, pop_queue_undo_snapshot, clear_queue_undo_snapshot, register_qfilter_token, resolve_qfilter_token, list_queue_views, save_queue_view, delete_queue_view` |
| `bot/utils/queue_scheduler.py` | `services::queue_scheduler` | `number, mode, job_host, cost, rank, stamp_missing` |
| `bot/utils/queue_utils.py` | `services::queue_utils` | `resolve_source_msg_id, report_cancelled_queue_save, QueueSnapshot, _persist_queue_change, persist_queue_metadata_locked, bump_queue_version, register_qm_key, _in_flight_upload_qids, _delivery_eta_qids, is_any_stage_active, get_protected_qids, get_first_pending_slot, protect_temp_path, get_protected_runtime_paths, resolve_qm_token, _queue_eta_encoder, _queue_encoder_remaining, _estimate_queue_job, estimate_queue_totals, _extract_status_msg_ids, q_dup_check, queue_status, get_queue_msg, turn_page, _pending_queue_snapshot, _pending_queue_count, _pending_queue_page, render_queue_manager_page, render_queue_item_actions, render_queue_item_presets, handle_queue_manage_callback, parse_tagged_episode, natural_episode_sort_key, __init__, restore, persist_retry, persist, record_removals, discard_removed_subtitles, publish_removals, release, _can_manage_item, persistence_alert, chunks, report_uncommitted_removal, discard_all, _fetch_user, page_estimate` |
| `bot/utils/rss_utils.py` | `services::rss_utils` | `feedparse, pause_rss_job, remove_rss_job, resume_rss_job, persist_rss_locked, rss_entry_link, _matches_rss_cursor, _entry_matches_cursor, rss_poll_running, rss_monitor, _rss_monitor_once, fake_event_handler, _validate_rss_entry_link, schedule_rss, _persist_rss_cursor` |
| `bot/utils/sample_utils.py` | `services::sample_utils` | `get_media_tool_semaphore, is_http_url, format_hms, escape_ffmpeg_filter_value, parse_time_to_seconds, _active_encode_count, _sample_ffmpeg_threads, _wrap_sample_ffmpeg_priority, _move_or_copy, _subprocess_kwargs, _kill_proc_tree, run_subprocess_exec, run_ffprobe_json, probe_media_details, _visual_sampling_interval, _strip_audio_for_estimate, SampleOptions, _parse_trim_spec, _tokenize_cli, parse_sample_args, get_effective_auto_sample_min_duration, compute_auto_sample_plan, build_auto_sample_options, skip_known_short_auto_sample, format_auto_sample_caption, compute_sample_segments, build_drawtext_filter, is_drawtext_error, build_sample_segment_args, build_concat_args, _sample_artifact_ready, _release_sample_scratch, generate_sample_montage, parse_crftest_args, _sanitize_crftest_vf, extract_base_encoder_settings, build_crf_updated_template, run_crftest, format_crftest_report, parse_crftest_est_args, run_compression_estimator, format_estimator_report, TrimOptions, parse_trim_args, SplitOptions, parse_split_args, build_trim_ffmpeg_args, compute_split_ranges, TrimNoVideoFramesError, _progress_has_stream_copy_output, _output_has_video_packet, run_trim_clip, split_file_for_telegram_limit, _read_stdout, _read_stderr, _add_crfs, list_parts, _next_val, _build_crftest_argv, local_identity` |
| `bot/utils/screenshot_utils.py` | `services::screenshot_utils` | `_lazy_pil, __getattr__, calculate_screenshot_timestamps, format_timestamp, overlay_timestamp_badge, _remove_file_quiet, _helper_screenshot_threads_and_conc, _wrap_screenshot_ffmpeg_priority, _is_http_url, _screenshot_frame_timeout, _extract_frame, _canon_path, _is_protected_directory, _forget_owned_album, _register_owned_album, _register_owned_file, generate_screenshots, cleanup_screenshots, _build_args, _run_attempt, _make_slot_extractor, _slot_extract, _finalize_primary, _extract_primary` |
| `bot/utils/sheet_utils.py` | `services::sheet_utils` | `_lazy_pil, __getattr__, _sheet_frame_concurrency, get_sheet_frame_semaphore, SheetOptions, parse_sheet_args, _load_sheet_font, _fit_sheet_line, _UnreadableSheetFrame, _open_sheet_frame, render_contact_sheet, generate_contact_sheet, format_sheet_caption, upload_contact_sheet, fits, render, prepare_owned_photo, extract_frames, available_frames, _exceeds_tg_photo_dims` |
| `bot/utils/smart_ops.py` | `services::smart_ops` | `speed, notify_owners, alert, check_speed, outcome, benchmarks, stats_pages, average, fmt` |
| `bot/utils/sqlite_state.py` | `services::sqlite_state` | `_CompatStr, SnapshotReader, pack, unpack, encode, legacy, WriteReceipt, State, __setstate__, find_class, __init__, run, rollback, close, read, _previous_rows, _replace_mapping, _replace, write` |
| `bot/utils/storyboard.py` | `services::storyboard` | `is_enabled, _ensure_loaded_locked, reset_memory, _finite_number, compute_auto_tags, normalize_tag, set_manual_tags, tags_for_record, compose_strip_jpeg, generate_placeholder_strip, _cache_limits, cache_strip, get_cached_strip, tag_summary` |
| `bot/utils/sub_utils.py` | `services::sub_utils` | `_canon_lang, _bomless_utf16_codec, _is_large_plain_utf8, _stage_large_identified_subtitle, _stage_utf8_subtitle_file, is_external_subtitle_file, escape_ffmpeg_sub_path, classify_subtitle_codec, _normalize_sub_entry, select_subtitle_stream, format_sub_tracks_list, _run_subprocess_in_cwd, dump_mkv_font_attachments, extract_subtitle_and_fonts, _parse_abs_stream_idx, strip_subtitle_maps_and_codecs, build_text_sub_filter, _inject_bitmap_sub_overlay, inject_hardsub_into_ffmpeg_cmd, HardsubOptions, parse_hardsub_args, choose_hardsub_output_ext, run_standalone_hardsub, format_hardsub_caption_html, reset_pending_hardsub_files, _prune_pending_hardsub_files, _trim_pending_hardsub_files, set_pending_hardsub_file, pop_pending_hardsub_file, list_fonts` |
| `bot/utils/target_size.py` | `services::target_size` | `parse_target_size_spec, compute_secant_crf, _parse_bps_token, _audio_channels, _auto_audio_index, _estimate_audio_bytes, _extract_vcodec_token, _detect_crf_bounds, _build_probe_video_args, _run_probe_slices, _video_probe_interval, estimate_crf_for_target_size, normalize_adaptive_crf_mode, parse_adaptive_crf_flag, _extract_numeric_crf, _max_crf_ceiling_for_codec, replace_crf_in_command, evaluate_adaptive_crf, score, _probe_pair, operation` |
| `bot/utils/telemetry.py` | `services::telemetry` | `_read_first_line, _read_cgroup_stat_value, _read_cgroup_stat_map, _read_cgroup_pressure, _read_optional_int, _resolve_self_cgroup_dirs, require_encode_probe_headroom, _attach_smoothed_pressure, read_container_memory, _read_proc_smaps_rollup, read_process_tree_memory, _try_malloc_trim, _self_rss_bytes, reclaim_memory, read_process_counts, is_low_ram_container, should_serialize_stage3, _norm_cache_advice_key, Stage3CacheAdvice, _stage3_file_cache_dominates, _stage3_can_run_degraded, _format_stage3_mem_breakdown, wait_for_stage3_ram_gate, _cpu_v2_paths, read_container_vcpus, _read_cgroup_cpu_usage_usec, read_container_cpu_percent, _prime_cpu_counters, collect_health_snapshot, render_health_card, current_queue_runway, render_queue_runway, __post_init__, add_paths, pending_paths, mark_advised, reset` |
| `bot/utils/tg_gate.py` | `services::tg_gate` | `_maybe_inject_chat_id_kwarg, _extract_percentage, _normalize_text, _categorize_method, _safe_int, _has_real_attr, _is_callback_query, _extract_inner_message, _extract_target_key_ids, _resolve_target, _is_telethon_callable, _has_pyrogram_client_or_chat, _is_telethon_message, _is_pyrogram_message, normalize_parse_mode, _has_pyrogram_buttons, _normalize_telethon_buttons, _prepare_edit_call_kwargs, _raise_flood_error, _parse_env_bool, _unwrap_query, _is_getfile_query, _is_floodwait_error, _extract_floodwait_seconds, _is_disconnect_error, RingThroughputTracker, TelegramMediaGate, TelegramProgressPublisher, _resolve_edit_callable, TelegramGate, __init__, record_download, record_upload, _rolling_mbps, rolling_dl_mbps, rolling_ul_mbps, snapshot, clear, _install_client_sem_debt_hook, register_client, _sync_client_getfile_semaphores, _adjust_semaphore, _acquire_with_debt, _get_dc_state, _maybe_decay_dc_state, _decay_idle_dc_states, _sync_getfile_permit_event, configure, has_foreground_download, _preempt_active_prefetches, download_slot, upload_slot, _sleep_until_cooldown_clear, getfile_slot, record_getfile_floodwait, record_getfile_disconnect, record_getfile_success, _refresh_session_last_used, _execute_getfile_rpc, execute_download, execute_upload, snapshot_aimd_counters, log_download_complete, _aggregate_aimd_state, log_upload_complete, record_transport_wait, record_connection_reset, get_per_dc_stats, get_transport_stats, reset_transport_stats, get_status, reset, install_session_interceptor, uninstall_session_interceptor, _setup_transport_log_listener, interval, min_percent_diff, _get_key, _evict_stale_states_locked, report_progress, _dispatch_delayed, cancel_job, cancel_message, media_download_slot, media_upload_slot, media_getfile_slot, execute_media_download, execute_media_upload, get_stats, get_telemetry, reset_stats, get_health_status, is_flood_storm_active, get_flood_storm_status, get_flood_wait_remaining, is_flooded, record_flood_wait, _minimum_dispatch_spacing, _acquire_pacing_slot, wait_if_flooded, execute, execute_media_group, safe_edit_message, publish_progress, cancel_progress, send_status_message, get_cached_user, get_cached_me, _TransportFilter, _debt_aware_release, filter, _intercepted_send, _intercepted_invoke, _intercepted_reap_media_sessions` |
| `bot/utils/time_utils.py` | `services::time_utils` | `_last_weekday_of_month, _EgyptRuleTZ, _get_configured_tz_name, validate_display_timezone, get_display_tz, _format_stdr, format_finish_clock, _parse_hhmm_pair, iter_encode_window_segments, project_finish_datetime_with_window, project_finish_clock_with_window, _is_finish_clock_enabled, format_eta_value, format_eta_line, _dst_bounds_utc, _is_dst, utcoffset, dst, tzname, fromutc` |
| `bot/utils/track_utils.py` | `services::track_utils` | `_schedule_clean_download, cleanup_track_session_async, _cancel_reaper_if_idle, _track_session_reaper, _ensure_reaper_running, prune_track_sessions, _trim_track_sessions, extract_picker_streams, probe_streams, create_track_session, get_track_session, pop_track_session, build_map_args_from_selection, _track_picker_page, build_tracks_text, build_tracks_keyboard, build_remux_selected_argv, _strip_existing_map_and_disp, _insert_map_tokens, _one_source_index, _keep_simple_filtered_output, apply_map_override, set_pending_next_map, peek_effective_job_map, clear_job_map_override, pop_effective_job_map, default_track_policy, normalize_lang_code, normalize_track_policy, get_track_policy, set_track_policy, _is_commentary_stream, _subtitle_codec_switches, _subtitle_codec_at, build_map_from_track_policy, format_track_policy_html, _do_clean, finish_cleanup` |
| `bot/utils/transfer_watchdog.py` | `services::transfer_watchdog` | `MissingReceipt, TransferStalled, Progress, advance, watch, transfer_limit, __init__, update` |
| `bot/utils/ui_utils.py` | `services::ui_utils` | `html_escape, expandable_quote, render_progress_bar, render_transfer_card, _normalize_style, _iter_button_layers, get_button_text, get_button_data, get_button_data_str, get_button_copy_text, get_button_url, build_telethon_copy_button, ui_button, build_copy_buttons, utf16_len, contains_telegram_html, _is_html_parse_mode, clamp_html_utf16, clamp_telegram_caption, nsfw_delivery_caption, _fmt_size_compact, _fmt_profile_video, _fmt_profile_tracks, format_encode_diff, _consume_plain` |
| `bot/utils/video_filters.py` | `services::video_filters` | `_split_top_level_commas, _insert_into_vf_chain, _insert_into_filter_complex, inject_vf_filter, normalize_hdr_mode, is_hdr_profile, _detect_cmd_video_target, is_8bit_target_cmd, _resolve_hdr_zscale_input_params, build_hdr_tonemap_filter, maybe_apply_hdr_tonemap, _crop_votes, _best_crop_vote, parse_cropdetect_stderr, _read_crop_probe, _crop_samples_agree, _align_crop, _crop_cannot_reach_minimum, compute_consensus_crop, _probe_crop_at_timestamp, detect_consensus_crop, _parse_fps_value, detect_corrupt_vfr_fps, apply_vfr_oom_guard, _replace_ffmpeg_output_path, ensure_compatible_output_container, apply_clean_metadata_flags, build_visual_restore_filter, preserve_source_depth, apply_visual_restore_to_cmd, _safe_val, count_votes, _median` |
| `bot/utils/video_intel.py` | `services::video_intel` | `enabled, language, select, tracks, option, low_rate, copy_streams, _explicit_single_video, _implicit_source_video, _alternate_video_profile, _early_fps_for_downscale, transform, prepare, picture` |
| `bot/utils/visual_scan_policy.py` | `services::visual_scan_policy` | `sample_plan, valid_scores, positive_score, verdict` |
| `bot/utils/watermark_utils.py` | `services::watermark_utils` | `default_watermark_config, load_watermark_config, restore_watermark_image_if_needed, save_watermark_config, _escape_drawtext, _find_font_file, is_watermark_configured, apply_watermark_to_ffmpeg_cmd` |
| `bot/utils/web_subs.py` | `services::web_subs` | `checked, store, retry_metadata, discard, inject` |
| `bot/utils/webhook_utils.py` | `services::webhook_utils` | `load, snapshot, change, payload, deliver, _drain, _enqueue, emit, stop, webhook_cmd` |
| `bot/utils/workflow_engine.py` | `services::workflow_engine` | `is_enabled, reset_memory, _ensure_loaded_locked, _validate_bounded_value, validate_condition, validate_action, validate_workflow, validate_dry_run_rules, validate_dry_run_items, _finite_metadata_number, _metadata_bool, _first_known, _extract_item_field, _legacy_workflow_matches, eval_condition, _legacy_action_preview, import_legacy_autorules, dry_run, list_workflows, save_workflow, delete_workflow, snapshot` |
| `bot/utils/wrapped_report.py` | `services::wrapped_report` | `is_enabled, _window_seconds, build_wrapped_stats, _storage_label, render_wrapped_card_png, wrapped_cmd, fitted, font_at` |
| `bot/utils/ytdlp_utils.py` | `services::ytdlp_utils` | `register_fallback_extractor, has_gallery_dl, _default_quality, parse_quality, _normalize_url_scheme, validate, normalize_media_url, dedup_url_key, canonical_item_id, entry_dedup_keys, _queue_entry_dedup_keys, looks_like_collection_url, unique_queue_filename, configured_url_dedup_scope, collect_existing_dedup_keys, find_duplicate_queue_qids, partition_duplicates, effective_concurrent_fragments, effective_buffer_size, effective_http_chunk_size, effective_range_connections, effective_range_threshold_bytes, _resolve_cookies_and_headers, _guard, _readline_bounded, _drain_stderr, _scrub_worker_text, _read_stderr_tail, _log_worker_failure, _authorize, _sanitize_extracted_items, _collect_worker_site_paths, _spawn_worker, _terminate_proc_group, _cleanup_worker, _shielded_cleanup_worker, extract_collection, _safe_child_path, _build_merge_argv, _merge_streams, effective_video_short_edge, _is_retryable_token_error, _file_starts_with_html, _file_starts_with_image, download, _wrapped_progress` |
| `bot/utils/ytdlp_worker.py` | `extract::ytdlp_worker` | `_sanitize_detail, _send, authorize, emit_event, audit, _exp_sleep, _effective_short_edge, _build_format_selector, _classify_kind, _entry_sort_key, _normalize_url_scheme, _canonicalize_pornhub_entry_url, _normalize_entry, _build_no_alpn_ssl_context, _load_filehost_extractors, _load_pornhub_extractor, _load_media_registry, _load_engine_adapters, _KeepAlivePool, _make_pooled_response, _make_keepalive_http_handler, _parse_content_range_total, _make_no_alpn_urllib_rh, _unwrap_permission_error, _download_ranged_http, _make_guarded_cls, _base_ydl_opts, _install_parent_deferred_merger, _ErrorCaptureLogger, _try_generic_kvs_fallback, _run_extract, _run_download, _append_extra_sys_path, main, __init__, _bucket, take, put, close_all, _PooledHTTPResponse, _KeepAliveHTTPHandler, _NoAlpnRetryUrllibRH, _emit_hooks, _record_fatal, GuardedDL, _no_sandbox_ffmpeg, _ParentDeferredMergerPP, debug, warning, error, _entry_dedup_keys, _record_file, progress_hook, _stream_order, closed, readable, _release, read, readline, readinto, close, __enter__, __exit__, _pooled_open, http_open, https_open, _host_needs_no_alpn, _remember_no_alpn_host, _make_sslcontext, _create_instance, _clear_instances, _get_instance, _worker, checked_redirect, save_cookies, build_request_director, urlopen, dl, process_info, available, can_merge, run` |
| `bot/web/__init__.py` | `web::__init__` | `owner_status, start_dashboard, stop_dashboard` |
| `bot/web/api.py` | `web::api` | `identity, current_settings, _PreEncodedJSON, _queue_conditional_payload, snapshot, apply_changes, encode_action, change, __init__, idle` |
| `bot/web/api_overview.py` | `web::api_overview` | `_active_control_id, _can_cancel_displayed_job, _encode_stage_meta, _encode_display_name, _nsfw_scan_summary, _dashboard_memory, _dashboard_disk, _transfer_wait_state, _compatible_expected_bytes, _prefetch_dashboard_sample, overview` |
| `bot/web/api_queue_actions.py` | `web::api_queue_actions` | `_restore_queue_locked, _restore_queue_and_batches_locked, _finalize_removed_queue_jobs, _save_dashboard_queue_change, _set_queue_preset_locked, queue_action, pending_key, configure_maps, configure, rollback, discard_subtitles, finalize_reorder` |
| `bot/web/api_queue_view.py` | `web::api_queue_view` | `_queue_source_host, _queue_source_view, _queue_item_view, inspect_queue_job, _queue_window, source_unchanged, name_is_ambiguous` |
| `bot/web/auth.py` | `web::auth` | `digest, address, Auth, web_cmd, approval, __init__, start, close, prune, issue, consume, send, valid, live, write, commit, touch, create, revoke, _rollback_if_latest` |
| `bot/web/intake.py` | `web::intake` | `_is_forbidden_ip, validate_public_http_url, RetryableHostnameLookup, resolve_and_validate_public_http_url, _resume_rss_scheduler, _primary_owner_id, _sanitize_optional_rename, _derive_url_filename_with_flag, _derive_url_filename, _insert_normal_job, _parse_optional_collection_args, _history_dedup_inputs, detect_url_intake_mode, _intake_flags, _opt_int` |
| `bot/web/intake_rss.py` | `web::intake_rss` | `_parse_filter_expr, _format_filter_expr, _extract_command_preset, _serialize_rss_feed, _rss_check_running, rss_snapshot, rss_action, _run_poll` |
| `bot/web/intake_uploads.py` | `web::intake_uploads` | `probe_url, torrent_magnet, torrent_backend, enqueue_torrent, _valid_subtitle, attach_subtitle, upload_aux, create_owned_directory, parse` |
| `bot/web/intake_urls.py` | `web::intake_urls` | `enqueue_direct_url, enqueue_bulk_urls` |
| `bot/web/media.py` | `web::media` | `_ThumbWait, _thumb_cache_limits, prune_transient_caches, _history_locator, history_has_original, history_id, _single_byte_range, byte_range, _item_size, _picture_area, _thumbnail_candidates, _image_mime, _cache_thumbnail, _thumbnail, _compatible_video, _media_busy, _media_admission, _thumbnail_admission, _cached_thumbnail, _history_item, _history_thumbnail, _watch_media_disconnect, telegram, _telegram_media, _FrameTooLarge, frame, timed_frame, _dashboard_frame, _frame_diagnostics, _extract_dashboard_frame, _preview_seek_seconds, preview_identity, _preview_source_offset, _frame_slot, preview, _image_url, _report_frames, _file_fingerprint, _pair_fingerprint, _source_offset, _compare_key, save_midpoint, remember_pair, _comparison_midpoints, _current_comparison_pair, compare, __init__, ranked, monitor, local_profile, source_is_current, current_attempt, pair_is_current, drain, _frame_raw_bytes` |
| `bot/web/ops.py` | `web::ops` | `APIError, _finite_float, _nonneg_int, active_preset_info, _OverviewDailyCache, live_logs_since, ops_snapshot, ops_action, __init__` |
| `bot/web/ops_backup.py` | `web::ops_backup` | `_reject_non_finite_json, _parse_finite_json_float, build_gzip_backup_with_warnings, build_gzip_backup, _decode_backup, _read_part_bounded, restore_upload, _check_entry_url, _pack` |
| `bot/web/ops_catalog.py` | `web::ops_catalog` | `presets_snapshot, preset_action, autorules_snapshot, autorule_action, quarantine_snapshot, quarantine_action, delete` |
| `bot/web/ops_history.py` | `web::ops_history` | `_measured_saved_pct, _legacy_saved_pct, _saved_pct, _history_display_value, _filter_sort_history, _build_lifetime_summary, _csv_safe_cell, history_export_csv, _daily_completed, _daily_utc_floor, _overview_daily_signature, overview_daily_series, daily_series, today_summary, history_snapshot, _merge_day, _saved_key, _ssim_key` |
| `bot/web/ops_queue.py` | `web::ops_queue` | `_extract_entry_host, dedup_queue_now, _parse_optional_mb_bound, bulk_remove_queue, pause_after_current_action, _matches` |
| `bot/web/progress.py` | `web::progress` | `TransferSlot, finish_transfer, _byte_count, _positive_float, display_basename, transfer, latest, __init__` |
| `bot/web/queue_bulk.py` | `web::queue_bulk` | `matches, Reviews, __init__, request` |
| `bot/web/rbac.py` | `web::rbac` | `is_enabled, is_snapshot_ready, _digest, _is_record_active, _prune_for_storage, _publish_snapshot_locked, reset_memory, _ensure_loaded, required_permission, role_allows, is_key_active, create_key, verify_key, revoke_key, list_keys, snapshot, _sort_key` |
| `bot/web/security.py` | `web::security` | `Budgets, check_write, opaque, Audit, __init__, check, record` |
| `bot/web/server.py` | `web::server` | `_security_headers, _OverviewSampler, _reject_non_finite_json, json_body, _trusted_hop, _trust_forwarded_headers, _rate_limit_addr_key, _client_rate_limit_key, _railway_public_host, _forwarded_proto, _is_secure_request, _allowed_origins, create_app, __init__, _finished, _sample_bundle, read_bundle, read, close, current, matches, security, health, login, request_code, poll, telegram_login, list_sessions, revoke, issue, logout, mutation, restore, backup_download, history_export, stream, on_shutdown, clear, headers_on_prepare, pwa_sw, js_module, wrapped_png, history_storyboard, _auth_still_valid, asset, pwa_icon, _send, send_overview, _is_known_history_id` |
| `bot/web/telegram_webapp.py` | `web::telegram_webapp` | `is_enabled, _owner_ids, verify_init_data, webapp_url, dashboard_cmd` |
| `bot/workers/__init__.py` | `workers::__init__` | `module data` |
| `bot/workers/auto/__init__.py` | `pipeline::__init__` | `module data` |
| `bot/workers/auto/job_control.py` | `pipeline::job_control` | `RunningStage, delivery_qids, bind_inline_upload_slot, dashboard_inline_upload_context, run_delivery, cancel, _finish_cancel, _delete_cancelled_progress, run, message_key, delete` |
| `bot/workers/auto/maintenance.py` | `pipeline::maintenance` | `last_delivery, _compress, send_backup, cleanup, _dispatch, configure, stop` |
| `bot/workers/auto/pipeline.py` | `pipeline::pipeline` | `PipelineShuttingDownError, is_pipeline_overlap_enabled, isolate_thumb_for_upload, cleanup_video_cover, gather_post_work, run_post_tasks, UploadPipelineManager, __init__, _ensure_loop, _ensure_worker_started, in_flight_qids, is_in_flight, is_active, active_context, maxsize, _bind_dashboard_upload_slot, dashboard_upload_context, get_status, _norm_path, active_paths, estimated_split_scratch_bytes, has_path_conflict, wait_if_path_conflicts, enqueue, wait_until_idle, ensure_disk_headroom, begin_shutdown, _ensure_checkpoint_preserved, shutdown, _finish_exit, cancel_all, reset, _upload_worker, _cleanup_cancel_markers, _cleanup_download_source, _maybe_send_quiet_followups, _process_job, invoke, retire_job, _on_upload_target_done, settle, _fetch_dl_mi` |
| `bot/workers/auto/pipeline_context.py` | `pipeline::pipeline_context` | `_utf16_len, build_encode_stats_html, _freeze_job_val, _freeze_mapping, UploadJobContext, __post_init__` |
| `bot/workers/auto/schedule.py` | `pipeline::schedule` | `addjob, parse_window_spec, format_window_hm, format_window_12h, is_within_window, _schedule_card_refresh, is_encode_window_closed, apply_window_state, reconcile_encode_window, _on_window_open, _on_window_close, _on_window_reconcile, _ensure_window_scheduler_started, configure_encode_window, disable_encode_window, get_encode_window_status, init_encode_window_on_startup, parse_digest_time, build_daily_digest_html, send_daily_digest, DigestScheduleSaveError, _persist_daily_digest_time, configure_daily_digest, disable_daily_digest, get_daily_digest_status, init_daily_digest_on_startup` |
| `bot/workers/auto/stage3_previews.py` | `pipeline::stage3_previews` | `_collect_ready_prefetch_paths, _record_gallery_timeline_outcome, run_stage3_post_previews, _run_gallery, _run_auto_sample, _run_auto_sheet, _gated_gallery, _gated_sample, _gated_sheet, _prep_gal_frame` |
| `bot/workers/auto/status.py` | `pipeline::status` | `batch_status_preview, _render_queue_status_preview, queue_status_preview, _status_queue_snapshot, _in_flight_upload_qids, encodestat, stateditor, autostat, Check, _current_sigs, conditions, wait, __init__` |
| `bot/workers/auto/transcode.py` | `pipeline::transcode` | `retire_job, update_metadata, schedule_retry, skip, _finish_skip, _wait_if_paused_for_encode, _stream_copy, _allow_smart_remux, TranscodeJob, thing` |
| `bot/workers/auto/transcode_delivery.py` | `pipeline::transcode_delivery` | `evaluate_larger_output_policy, _build_effective_job_caption, forward_, _is_quiet_mode, _ensure_quiet_stats, _ensure_run_session, _reset_run_session, _record_quiet_job_outcome, _update_quiet_dashboard, _build_mission_recap_card, _send_final_recap, _maybe_send_quiet_digest, _maybe_send_run_recap, _maybe_send_quiet_milestone_digest, job_lineage, resolve_anilist_video_cover_for_job` |
| `bot/workers/auto/transcode_download.py` | `pipeline::transcode_download` | `_advise_downloaded_file_cache, _VolumeNeed, _DiskReservation, _disk_guard_plan, acquire, _hydrate_job_name_if_provisional, add, disk_plan, check_disk_admission, _disk_names, _FallbackSender, validate_resume, ready_credit, __init__, mention, _move_file` |
| `bot/workers/auto/transcode_encode.py` | `pipeline::transcode_encode` | `encode_media, _invalid_output, _invalid_final` |
| `bot/workers/auto/transcode_encode_calibration.py` | `pipeline::transcode_encode_calibration` | `_adaptive_calibration_decision, _encode_duration_ms, record_calibration` |
| `bot/workers/auto/transcode_encode_exec.py` | `pipeline::transcode_encode_exec` | `execute_attempts, run_encode, sample, resume_prefetch, _move_or_copy, _lad_caption_for_rung, _lad_encode, _lad_deliver, _lad_checkpoint, retry_quality` |
| `bot/workers/auto/transcode_encode_policy.py` | `pipeline::transcode_encode_policy` | `_picture_validation, _read_mux_args, _finalize_media_policy, _studio_output_index, _studio_output_start, _merge_ffmpeg_filter_arg, _studio_selected_track_metadata, _apply_studio_plan_to_command, _early_autosub_profile, _prepare_low_ram_autosub, _apply_media_os_encode_hooks, indexed, select` |
| `bot/workers/auto/transcode_ladder.py` | `pipeline::transcode_ladder` | `_is_resolution_scale_segment, _scale_video_graph, parse_ladder_heights, _even_height, filter_ladder_rungs, build_ladder_output_path, format_ladder_caption, apply_ladder_height_to_cmd, ladder_delivery_status, _output_size, run_ladder_job` |
| `bot/workers/auto/transcode_post.py` | `pipeline::transcode_post` | `deliver, cleanup, _on_upload_target_done, _fetch_dl_mi` |
| `bot/workers/auto/transcode_prep.py` | `pipeline::transcode_prep` | `_shell_safe_meta, _compute_another_subs, another, _has_unquoted_shell_syntax, _find_ffmpeg_binary_index, _ensure_nonblocking_ffmpeg_args, _quote_unquoted_shell_arg, _format_shell_placeholder_value, _substitute_shell_template, _ensure_nonblocking_ffmpeg_shell, _compute_pass_index, _extract_target_codec, _resolve_effective_parse_name, evaluate_media_os_workflows, _evaluate_post_probe_autorules, _extract_map_kept_stream_indices, _reconcile_track_dispositions_for_map, _build_ffmpeg_exec, _build_ffmpeg_cmd, _disambiguate_protected_out_path, execute_encode_with_fallback, telegram_media_dc, _resolve_encode_template, exact_variant_recipe, _remap_kind, _is_protected, _run_attempt, _start_attempt` |
| `bot/workers/auto/transcode_retry.py` | `pipeline::transcode_retry` | `classify_failure_category, _serialize_failed_job_record, _deserialize_failed_job_record, persist_failed_jobs, load_failed_jobs_from_disk, _recent_failure_metrics, record_failure, _record_failed_job, _retry_record, _retry_number, retry_attempts, retry_deadlines, _job_failure_scopes, retry_eligible_at, get_next_retry_wake_seconds, _stagger_retry_scope, defer_retry, upload_retry_scope, get_next_processable_job, _prepare_retry_state, notify` |
| `bot/workers/auto/transcode_state.py` | `pipeline::transcode_state` | `ResumeState, downgrade` |
| `bot/workers/downloaders/__init__.py` | `ingress::__init__` | `module data` |
| `bot/workers/downloaders/dl_cache.py` | `ingress::dl_cache` | `_effective_prefetch_max_ram_pct, _wait_prefetch_memory, _prefetch_stage_path, dashboard_ready_sizes, dashboard_ready_file, dashboard_prefetch_context, cancel_prefetch, hold_background_prefetch, clear_self_cache, _next_prefetch_target, cache_dl` |
| `bot/workers/downloaders/dl_helpers.py` | `ingress::dl_helpers` | `module data` |
| `bot/workers/downloaders/dl_prefetch.py` | `ingress::dl_prefetch` | `PrefetchManager, reconcile_prefetch_with_queue, __init__, _qid_hex, part_path, ready_path, max_items, compute_usable_budget_bytes, has_disk_budget, ready_snapshot, _verified_ready_file, dashboard_ready_file, dashboard_ready_sizes, prune_missing, has_ready, is_in_flight, has_any_in_flight, register_ready, _evict_excess, find_qid_by_dl, get_in_flight, _same_atomic_rename_device, reusable_ready_bytes, _file_identity, _target_identity, _promotion_stage, _copy_ready_to_stage, _remove_stage, claim_ready, claim_ready_async, discard, record_progress, in_flight_progress, _suppress_prefetch_reason, cleanup_orphaned_staging_files, get_status, still_owned, mark_created` |
| `bot/workers/downloaders/dl_torrent.py` | `ingress::dl_torrent` | `clean_aria_dl, rm_leech_file, get_qbclient, rm_torrent_file, rm_torrent_tag, get_files_from_torrent, get_leech_name, base_get_torrent, get_torrent` |
| `bot/workers/downloaders/dl_transfer.py` | `ingress::dl_transfer` | `record_download_heartbeat, get_download_heartbeat, _prefetch_progress_cb, download2, progress_for_pyrogram, _run_download, _cascade_next_prefetch` |
| `bot/workers/downloaders/download.py` | `ingress::download` | `Downloader` |
| `bot/workers/downloaders/download_direct.py` | `ingress::download_direct` | `DirectHTTP, _download_http_direct, _fetch_http, fetch, available_bytes, _reject_non_video_ctype, _reject_non_video_magic, _try_ranged_direct, _stream_response_to_tmp, _pwrite_all, _worker` |
| `bot/workers/downloaders/download_dispatch.py` | `ingress::download_dispatch` | `Dispatch, __init__, get_dl_info, __str__, gen_buttons, log_download, start, start3, register, un_register, clean_download, download_timeout, wait` |
| `bot/workers/downloaders/download_metadata.py` | `ingress::download_metadata` | `_styled_ikb, _dl_info_to_html, validate_pyrogram_media, telegram_media_size` |
| `bot/workers/downloaders/download_progress.py` | `ingress::download_progress` | `TransferProgress, progress_for_pyrogram, progress_for_ytdlp, progress_for_aria2, progress_for_qbit` |
| `bot/workers/downloaders/download_ytdlp.py` | `ingress::download_ytdlp` | `YtDlp, start2, _on_yt_progress, _on_yt_meta, fetch` |
| `bot/workers/encoders/__init__.py` | `encode::__init__` | `module data` |
| `bot/workers/encoders/encode.py` | `encode::encode` | `register_encoder, unregister_encoder, get_active_encoder, get_all_active_encoders, kill_all_active_encoders, Encoder, __init__, _init_buttons, __str__, is_cancelled, start, _read_stdout_stream, _read_stderr_stream, _build_stderr_bytes, get_stderr_text, _get_paused_seconds, _get_active_elapsed_seconds, _signal_process_tree, pause, resume, refresh_progress_card, _get_output_file_bytes, _sample_process_tree_cpu_seconds, _check_stall, snooze_stall_watchdog, handle_stall_action, _notify_stall, _check_disk_space_once, _watchdog, _force_kill, _compute_eta_seconds, _compute_size_projection, _format_progress_messages, get_progress_summary, _progress_updater, _send_final_progress, callback, _cleanup_runtime_state, abort_unawaited, await_completion` |
| `bot/workers/encoders/encode_cmd.py` | `encode::encode_cmd` | `_has_unquoted_shell_ops, _cmd_tokens, _find_ffmpeg_output_pos, _collapse_unquoted_newlines, sanitize_ffmpeg_template, _find_ffmpeg_token_index, build_oom_hevc_command, build_low_memory_command, _merge_colon_params, _cap_colon_param_ints, _cap_x265_pool_params, _scaled_dimensions, apply_cgroup_tune, _sanitize_cmd, prepare_ffmpeg_args, prepare_ffmpeg_command, _resolve_ffmpeg_nice, apply_ffmpeg_nice_args, apply_ffmpeg_nice_command, apply_ffmpeg_ionice_args, apply_ffmpeg_ionice_command, apply_visual_restore, apply_smart_audio_mode` |
| `bot/workers/encoders/encode_fallback.py` | `encode::encode_fallback` | `_extract_stderr_tail, _classify_stderr, map_preset_for_sw_codec, _split_top_level_colons, _split_top_level_semicolons, _clean_hw_vf_string, _clean_hw_filter_complex_string, _detect_target_hw_codec, detect_hw_encoder_failure, rewrite_hw_to_sw_command, _codec_family, _parse_scale_dim_bound, _parse_even_min_cap, _parse_vf_for_smart_remux, maybe_prepare_smart_remux, detect_oom_failure, _norm_history_filename, _history_byte_count, _history_saved_pct, detect_already_encoded_duplicate, evaluate_output_bloat` |
| `bot/workers/encoders/encode_progress.py` | `encode::encode_progress` | `_buttons_signature, _parse_progress_text, FFmpegProgressState, FFmpegProgressParser, StderrProgressParser, __init__, _finish_size_packet, estimated_output_bytes, _accept_clock_source, update, get_processed_seconds, feed_chunk, flush` |
| `bot/workers/handlers/__init__.py` | `telegram::handlers::__init__` | `module data` |
| `bot/workers/handlers/automation.py` | `telegram::handlers::automation` | `_split_subcommand, autorule_cmd, _get_latest_caption_preview_context, capfmt_cmd, cleanname_cmd, _preview_rule, autorule_preview_callback` |
| `bot/workers/handlers/e_callbacks.py` | `telegram::handlers::e_callbacks` | `_same_user, _can_navigate_panel, _extract_query_id, _is_telethon_query, _mark_query_handled, _is_query_handled, wrap_callback_handler, _fast_qparse, get_next, _resolve_encoder_job, pres, _skip_impl, skip, skip_jobs, _toggle_encode_pause, epause_callback, eresume_callback, stats, dl_stat, download_button_callback, v_info, back, upload_button_callback, cancel_turn_callback, ihelp_callback, icommands_callback, beck_callback, turn_page_callback, preview_actions_callback, crftest_apply_callback, crftest_dismiss_callback, estimator_callback, tracks_picker_callback, disk_tools_callback, failed_jobs_callback, preset_tools_callback, retry_buttons, retry_notice, retry_job, retry_job_callback, stall_watchdog_callback, confirm_yes_callback, confirm_no_callback, flex_tools_callback, settings_panel_callback, queue_manage_callback, history_stats_callback, autorule_proposal_callback, queue_view_callback, qfilter_actions_callback, dup_force_enqueue_callback, yt_collection_callback, health_panel_callback, noop_callback, fallback_callback_handler, _resolve_callback_handler, overflow_callback_router, dispatch_telethon_callback, register_authoritative_callback_handlers, get_callback_registry, log_callback_registry, wrapper` |
| `bot/workers/handlers/manage.py` | `telegram::handlers::manage` | `feedparse, discap, auto_rename, v_auto_rename, del_auto_rename, filter, vfilter, rmfilter, _atomic_download_replace, save_thumb, del_thumb` |
| `bot/workers/handlers/manage_diag.py` | `telegram::handlers::manage_diag` | `_set_rename, _override, custom_rename, set_mux_args, get_mux_args, change, check, reffmpeg, reffmpeg2, version2, _preset_durability_note, preset_cmd, preset_callback, spoiler_cmd, watermark_cmd, testcmd_cmd` |
| `bot/workers/handlers/manage_lifecycle.py` | `telegram::handlers::manage_lifecycle` | `_strip_confirm_force_flag, _execute_nuke_action, nuke, restart, update2, clean_all_aria2, clean_all_qb, _persist_runtime_setting, _execute_clean_queue, _execute_clean_all, clean, allowgroupenc, pause, pauseafter, fc_forward, _on_nuke, _on_clean_all, _on_clean_q` |
| `bot/workers/handlers/manage_rss.py` | `telegram::handlers::manage_rss` | `_rss_write, rss_handler, rss_list, rss_get, rss_editor, del_rss, rss_sub, parse_filter` |
| `bot/workers/handlers/media_streams.py` | `telegram::handlers::media_streams` | `_handle_tracks_rule_subcmd, tracks_cmd, tracks_callback, _download_pyro_doc_to_path, _send_studio_document, norm_cmd, hardsub_cmd, _status_cb` |
| `bot/workers/handlers/media_tools.py` | `telegram::handlers::media_tools` | `_get_sender_id, _resolve_pyro_message, _get_pyro_reply_target, _acquire_media_source, history_cmd, handle_history_stats_callback, _has_active_encode, _build_disk_view, disk_cmd, disk_callback, _render_quiet_status, quiet_cmd, _format_failed_ts, _failed_item_category, QueueRetryError, _requeue_failed_jobs, _clear_failed_jobs, _clear_failed_locked, _build_failed_view, failed_cmd, failed_callback, _format_window_status_html, window_cmd, digest_cmd, validated_url` |
| `bot/workers/handlers/media_trim.py` | `telegram::handlers::media_trim` | `_get_active_ffmpeg_template, sample_cmd, _register_estimator_session, crftest_cmd, apply_crftest_callback, dismiss_crftest_callback, estimator_action_callback, trim_cmd, _split_output_name, split_cmd, _status_cb` |
| `bot/workers/handlers/media_visuals.py` | `telegram::handlers::media_visuals` | `_send_chart_photo, sheet_cmd, diff_cmd, _msg_to_compare_spec, _download_compare_media, compare_cmd, qplan_cmd, parse_abtest, comparison_buttons, flex_callback, abtest_cmd, probe_cmd, _resolve_token_spec, _materialize, _status_cb` |
| `bot/workers/handlers/queue.py` | `telegram::handlers::queue` | `_remove_job_metadata, _finish_removals, _cleanup_cleared_job_state, _remove_jobs_locked, clearqueue, edit_batch, edit_queue, promote_queue, queue_dry_run_preview, cancel_active_encode_cmd, _clear_protected_snapshot, _execute_clear_all, _on_clear_all` |
| `bot/workers/handlers/queue_backup.py` | `telegram::handlers::queue_backup` | `read_backup, qexport_cmd, qimport_cmd, _parse_qimport` |
| `bot/workers/handlers/queue_bulk.py` | `telegram::handlers::queue_bulk` | `_natural_tokens, _parse_leading_num, _series_sort_key, _sort_key_metric, _protected_telegram_slots, _fill_pending_slots, sort_queue, move_queue, _execute_bulk_queue_action, qbulk_cmd, qundo_cmd, QueueRevisionConflict, sort_pending, _mark_bulk_explicit_field, sorted_items` |
| `bot/workers/handlers/queue_enqueue.py` | `telegram::handlers::queue_enqueue` | `module data` |
| `bot/workers/handlers/queue_enqueue_admission.py` | `telegram::handlers::queue_enqueue_admission` | `sync_active_queue_uids, remove_active_queue_uid, _extract_media_unique_id, _disambiguate_filename, _format_age_short, _register_dup_force_token, _get_item_priority, _get_in_flight_upload_qids, _batch_insert_queue_items, insert_restore_rows, _insert_queue_item_with_priority, _attach_queue_meta, insert_run` |
| `bot/workers/handlers/queue_enqueue_collection.py` | `telegram::handlers::queue_enqueue_collection` | `_register_yt_collection_token, _enqueue_yt_collection_items, yt_collection_callback` |
| `bot/workers/handlers/queue_enqueue_handlers.py` | `telegram::handlers::queue_enqueue_handlers` | `_pencode_worker, enqueue_pencode_message, _available_link_qid, enleech, enleech2, enselect, pencode, dup_force_callback, add_multi, addqueue, ladder_cmd, _fail_reply, _delayed_pencode_multi, _rollback_ladder` |
| `bot/workers/handlers/queue_enqueue_parse.py` | `telegram::handlers::queue_enqueue_parse` | `_extract_yt_collection_flags, _resolve_priority_flag, _resolve_preset_flag_name, _resolve_target_size_flag, _resolve_tonemap_flag, _extract_preencode_intel_flags, _extract_studio_job_flags, _extract_autosub_flag, _extract_explicit_autorule_fields, _apply_enqueue_autorules, _quote_for_line_split, _quote_tok` |
| `bot/workers/handlers/queue_views.py` | `telegram::handlers::queue_views` | `listqueue, listqueuep, _snapshot_filter_metadata, qfilter_cmd, qfilter_callback, _saved_view_matches, _queue_views_command, saved_queue_view_callback` |
| `bot/workers/handlers/rebut.py` | `telegram::handlers::rebut` | `_validate_media_link, _parse_logs_command, _send_log_chunks, getlogs, getthumb, en_download, getminfo, en_rename, en_mux, en_upload, en_list, en_airing, en_anime, _subst_meta` |
| `bot/workers/handlers/settings.py` | `telegram::handlers::settings` | `normalize_larger_output_policy, _sync_marker_file, normalize_night_preset_name, normalize_night_window, snapshot_runtime_settings, update_runtime_setting, apply_settings_dict, save_settings_store, init_settings_on_startup, _badge, apply_profile, intel_nav, intel_group, intel_panel, render_settings_panel, persist_setting, settings_cmd, handle_settings_callback_action, handle_settings_callback, apply, import_settings` |
| `bot/workers/handlers/stuff.py` | `telegram::handlers::stuff` | `up, status, health_cmd, health_callback, _start_buttons, _build_start_text, start, help, ihelp, beck, _change_permission, temp_unauth, temp_auth, _render_icommands_section, _render_icommands_all, build_icommands_view, icommands, _lbl, _style` |
| `bot/workers/uploaders/__init__.py` | `delivery::__init__` | `module data` |
| `bot/workers/uploaders/coordinator.py` | `delivery::coordinator` | `_split_state_key, _remaining_split_parts_exist, has_reusable_split_parts, cleanup_split_upload_state, UploadResult, UploadStageResult, upload_to_all, _upload_telegram, _upload_turbo, make_delivery_receipt, deliver_cached_variant, overall_success, overall_status, summary, _cancel_peer, _notify_done, publish_dashboard_slot, _cancel_check, background_upload` |
| `bot/workers/uploaders/dump.py` | `delivery::dump` | `dumpdl` |
| `bot/workers/uploaders/gallery.py` | `delivery::gallery` | `_is_non_recoverable_bad_request, _build_media_item, upload_screenshot_gallery, copy_gallery_to_log, _send_batch, _send_with_reply_fallback, _revalidate_conservative, _deliver_isolated` |
| `bot/workers/uploaders/turbo.py` | `delivery::turbo` | `TurboUploadResult, _extract_turbo_success_payload, get_turbo_upload_server, _TurboUploadCancelled, upload_to_turbo_direct, _is_cancelled, _iter_file_chunks` |
| `bot/workers/uploaders/upload.py` | `delivery::upload` | `_is_reply_id_invalid_error, _is_video_cover_error, _callable_accepts_video_cover, _call_send_video, _resolve_upload_thumb, _extract_reply_params, Uploader, __init__, __str__, start, upload_video, progress_for_pyrogram` |
| `update.py` | `update` | `is_railway_environment, varsgetter, varssaver, update` |
| `scripts/transcribe_video.py` | `scripts::transcribe_video` | `TranscriptionStageError, run_local_stage, windows, probe_audio, boost_quiet_pcm, decode_pcm_bytes, decode_pcm, cpp_cues, native_segments, owned_cues, timestamp, write_cues, render_cues, time_budget, staging_filesystem_type, staging_disk_free, staged_pcm_budget, advise_pcm_cache_away, stage_pcm_windows, check_staged_vad_runtime, read_vad_json, validate_vad_requests, validate_vad_chunks, vad_stage_worker, stage_vad_plan, reclaim_staged_vad_heap, faster_whisper_segments, vosk_owned_cues, vosk_result_words, vosk_segments, local_progress, read_local_progress, local_worker_phase, read_worker_phase, sampled_phase, record_phase_memory, phase_memory_report, worker, terminate, _cgroup_path_parts, _mountinfo_path, _cgroup_mount_roots, _cgroup_memory_paths, _cgroup_memory_reading, cgroup_available_mib, memory_abort_detail, _requires_container_headroom, _check_worker_memory, check_headroom, preflight, supervise, request_stop, main, __init__, finished` |
| `encode_banned.py` | `encode_banned` | `encode_banned_files` |

### Upstream yt-dlp 2026.12.12 catalog before policy filtering (1755)

Owner `extract::yt_dlp`

`ABCIE` `ABCIViewIE` `ABCIViewShowSeriesIE` `ABCOTVSClipsIE` `ABCOTVSIE` `ACastChannelIE` `ACastIE` `ADNIE` `ADNSeasonIE` `AENetworksCollectionIE`

`AENetworksIE` `AENetworksShowIE` `AGalegaIE` `AMCNetworksIE` `APAIE` `ARDAudiothekIE` `ARDAudiothekPlaylistIE` `ARDBetaMediathekIE` `ARDMediathekCollectionIE` `AZMedienIE`

`AbcNewsIE` `AbcNewsVideoIE` `AbemaTVIE` `AbemaTVTitleIE` `AcFunBangumiIE` `AcFunVideoIE` `AcademicEarthCourseIE` `AdobeConnectIE` `AdobeTVVideoIE` `AdultSwimIE`

`AeonCoIE` `AfreecaTVCatchStoryIE` `AfreecaTVIE` `AfreecaTVLiveIE` `AfreecaTVUserIE` `AitubeKZVideoIE` `AlJazeeraIE` `AliExpressLiveIE` `AlibabaIE` `AllocineIE`

`AllstarIE` `AllstarProfileIE` `AlphaPornoIE` `AltCensoredChannelIE` `AltCensoredIE` `AluraCourseIE` `AluraIE` `AmHistoryChannelIE` `AmadeusTVIE` `AmaraIE`

`AmazonMiniTVIE` `AmazonMiniTVSeasonIE` `AmazonMiniTVSeriesIE` `AmazonReviewsIE` `AmazonStoreIE` `AmericasTestKitchenIE` `AmericasTestKitchenSeasonIE` `AndereTijdenIE` `AngelIE` `AnimalPlanetIE`

`Ant1NewsGrArticleIE` `Ant1NewsGrEmbedIE` `AntennaGrWatchIE` `AnvatoIE` `AolIE` `AparatIE` `AppleConnectIE` `ApplePodcastsIE` `ArcPublishingIE` `ArchiveOrgIE`

`ArnesIE` `Art19IE` `Art19ShowIE` `ArteTVCategoryIE` `ArteTVEmbedIE` `ArteTVIE` `ArteTVPlaylistIE` `AsobiChannelIE` `AsobiChannelTagURLIE` `AsobiStageIE`

`AtScaleConfEventIE` `AtresPlayerIE` `AudiMediaIE` `AudioBoomIE` `AudiodraftCustomIE` `AudiodraftGenericIE` `AudiomackAlbumIE` `AudiomackIE` `AudiusIE` `AudiusPlaylistIE`

`AudiusProfileIE` `AudiusTrackIE` `BBCCoUkArticleIE` `BBCCoUkIE` `BBCCoUkIPlayerEpisodesIE` `BBCCoUkIPlayerGroupIE` `BBCCoUkPlaylistIE` `BBCIE` `BBVTVIE` `BBVTVLiveIE`

`BBVTVRecordingsIE` `BFIPlayerIE` `BFMTVArticleIE` `BFMTVIE` `BFMTVLiveIE` `BRIE` `BTArticleIE` `BTVPlusIE` `BTVestlendingenIE` `BYUtvIE`

`BaiduVideoIE` `BanByeChannelIE` `BanByeIE` `BandcampAlbumIE` `BandcampIE` `BandcampUserIE` `BandcampWeeklyIE` `BandlabIE` `BandlabPlaylistIE` `BannedVideoIE`

`BeaconTvIE` `BeatportIE` `BeegIE` `BehindKinkIE` `BerufeTVIE` `BetIE` `BibelTVLiveIE` `BibelTVSeriesIE` `BibelTVVideoIE` `BigoIE`

`BildIE` `BiliBiliBangumiIE` `BiliBiliBangumiMediaIE` `BiliBiliBangumiSeasonIE` `BiliBiliDynamicIE` `BiliBiliIE` `BiliBiliPlayerIE` `BiliBiliSearchIE` `BiliIntlIE` `BiliIntlSeriesIE`

`BiliLiveIE` `BilibiliAudioAlbumIE` `BilibiliAudioIE` `BilibiliCategoryIE` `BilibiliCheeseIE` `BilibiliCheeseSeasonIE` `BilibiliCollectionListIE` `BilibiliFavoritesListIE` `BilibiliPlaylistIE` `BilibiliSeriesListIE`

`BilibiliSpaceAudioIE` `BilibiliSpaceVideoIE` `BilibiliWatchlaterIE` `BioBioChileTVIE` `BiographyIE` `BitChuteChannelIE` `BitChuteIE` `BitmovinIE` `BlackboardCollaborateIE` `BlackboardCollaborateLaunchIE`

`BleacherReportCMSIE` `BleacherReportIE` `BlerpIE` `BlobIE` `BloggerIE` `BloombergIE` `BlueskyIE` `BongaCamsIE` `BoostyIE` `BostonGlobeIE`

`BoxCastVideoIE` `BoxIE` `BpbIE` `BrainPOPELLIE` `BrainPOPEspIE` `BrainPOPFrIE` `BrainPOPIE` `BrainPOPIlIE` `BrainPOPJrIE` `BravoTVIE`

`BreitBartIE` `BrightcoveLegacyIE` `BrightcoveNewIE` `BrilliantpalaClassesIE` `BrilliantpalaElearnIE` `BundesligaIE` `BundestagIE` `BunnyCdnIE` `BusinessInsiderIE` `BuzzFeedIE`

`C56IE` `CAM4IE` `CBCGemContentIE` `CBCGemIE` `CBCGemLiveIE` `CBCGemOlympicsIE` `CBCGemPlaylistIE` `CBCIE` `CBCListenIE` `CBCPlayerIE`

`CBCPlayerPlaylistIE` `CBSIE` `CBSLocalArticleIE` `CBSLocalIE` `CBSLocalLiveIE` `CBSNewsEmbedIE` `CBSNewsIE` `CBSNewsLiveIE` `CBSNewsLiveVideoIE` `CBSSportsEmbedIE`

`CBSSportsIE` `CCCIE` `CCCPlaylistIE` `CCMAIE` `CCTVIE` `CDAFolderIE` `CDAIE` `CGTNIE` `CHZZKLiveIE` `CHZZKVideoIE`

`CJSWIE` `CNBCVideoIE` `CNNIE` `CNNIndonesiaIE` `CPACIE` `CPACPlaylistIE` `CPTwentyFourIE` `CSpanCongressIE` `CSpanIE` `CTVNewsIE`

`CaltransIE` `CamFMEpisodeIE` `CamFMShowIE` `CamModelsIE` `CamsodaIE` `CamtasiaEmbedIE` `Canal1IE` `CanalAlphaIE` `Canalc2IE` `CanalplusIE`

`CanalsurmasIE` `CaracolTvPlayIE` `CellebriteIE` `CeskaTelevizeIE` `CharlieRoseIE` `ChaturbateIE` `ChilloutzoneIE` `CieloTVItIE` `CinemaxIE` `CinetecaMilanoIE`

`CineverseDetailsIE` `CineverseIE` `CiscoLiveSearchIE` `CiscoLiveSessionIE` `CiscoWebexIE` `ClipRsIE` `ClipchampIE` `CloserToTruthIE` `CloudflareStreamIE` `CloudyCDNIE`

`ClubicIE` `ClypIE` `ComedyCentralIE` `CommonMistakesIE` `ConanClassicIE` `CondeNastIE` `CookingChannelIE` `CorusIE` `CoubIE` `CozyTVIE`

`CrackedIE` `CraftsyIE` `CroatianFilmIE` `CrooksAndLiarsIE` `CrowdBunkerChannelIE` `CrowdBunkerIE` `CrtvgIE` `CtsNewsIE` `CultureUnpluggedIE` `CuriosityStreamCollectionsIE`

`CuriosityStreamIE` `CuriosityStreamSeriesIE` `CybraryCourseIE` `CybraryIE` `DBTVIE` `DFBIE` `DHMIE` `DLFCorpusIE` `DLFIE` `DLiveStreamIE`

`DLiveVODIE` `DPlayIE` `DRBonanzaIE` `DRTVIE` `DRTVLiveIE` `DRTVSeasonIE` `DRTVSeriesIE` `DTubeIE` `DVTVIE` `DWArticleIE`

`DWIE` `DacastPlaylistIE` `DacastVODIE` `DagelijkseKostIE` `DailyMailIE` `DailyWireIE` `DailyWirePodcastIE` `DailymotionIE` `DailymotionPlaylistIE` `DailymotionSearchIE`

`DailymotionUserIE` `DamtomoRecordIE` `DamtomoVideoIE` `DangalPlayIE` `DangalPlaySeasonIE` `DaumClipIE` `DaumIE` `DaumPlaylistIE` `DaumUserIE` `DaystarClipIE`

`DctpTvIE` `DemocracynowIE` `DestinationAmericaIE` `DetikEmbedIE` `DeuxMIE` `DeuxMNewsIE` `DigitalConcertHallIE` `DigitallySpeakingIE` `DigitekaIE` `DigiviewIE`

`DiscogsReleasePlaylistIE` `DiscoveryLifeIE` `DiscoveryNetworksDeIE` `DiscoveryPlusIE` `DiscoveryPlusIndiaIE` `DiscoveryPlusIndiaShowIE` `DiscoveryPlusItalyIE` `DiscoveryPlusItalyShowIE` `DisneyIE` `DouyinIE`

`DouyuShowIE` `DouyuTVIE` `DrTalksIE` `DrTuberIE` `DreiSatIE` `DropboxIE` `DropoutIE` `DropoutSeasonIE` `DumpertIE` `DuoplayIE`

`EMPFlixIE` `ERRArhiivIE` `ERRJupiterIE` `ERTFlixCodenameIE` `ERTFlixIE` `ERTWebtvEmbedIE` `ESPNArticleIE` `ESPNCricInfoIE` `ESPNIE` `EUScreenIE`

`EWETVIE` `EWETVLiveIE` `EWETVRecordingsIE` `EbaumsWorldIE` `EbayIE` `EbayLiveIE` `EggheadCourseIE` `EggheadLessonIE` `EggsArtistIE` `EggsIE`

`EinsUndEinsTVIE` `EinsUndEinsTVLiveIE` `EinsUndEinsTVRecordingsIE` `ElPaisIE` `ElTreceTVIE` `ElementorEmbedIE` `ElonetIE` `EmbedlyIE` `EpiconIE` `EpiconSeriesIE`

`EpidemicSoundIE` `EplusIbIE` `EpochIE` `EpornerIE` `EroProfileAlbumIE` `EroProfileIE` `ErocastIE` `EttuTvIE` `EuroParlWebstreamIE` `EuropaIE`

`EuropeanTourIE` `EurosportIE` `ExpressenIE` `FC2EmbedIE` `FC2IE` `FC2LiveIE` `FOX9IE` `FOX9NewsIE` `FOXIE` `FacebookAdsIE`

`FacebookIE` `FacebookPluginsVideoIE` `FacebookRedirectURLIE` `FacebookReelIE` `FancodeLiveIE` `FancodeVodIE` `FathomIE` `FaulioIE` `FaulioLiveIE` `FazIE`

`FczenitIE` `FifaIE` `FilmArchivIE` `FilmOnChannelIE` `FilmOnIE` `FilmwebIE` `FirstTVIE` `FirstTVLiveIE` `FiveTVIE` `FiveThirtyEightIE`

`FlexTVIE` `FlickrIE` `FloatplaneChannelIE` `FloatplaneIE` `FolketingetIE` `FoodNetworkIE` `FootyRoomIE` `Formula1IE` `FourTubeIE` `FoxNewsArticleIE`

`FoxNewsIE` `FoxNewsVideoIE` `FoxSportsIE` `FptplayIE` `FrancaisFacileIE` `FranceCultureIE` `FranceTVIE` `FranceTVInfoIE` `FranceTVSiteIE` `FreeTvIE`

`FreeTvMoviesIE` `FreesoundIE` `FreespeechIE` `FrontendMastersCourseIE` `FrontendMastersIE` `FrontendMastersLessonIE` `FunkIE` `Funker530IE` `FuxIE` `FuyinTVIE`

`GBNewsIE` `GDCVaultIE` `GMANetworkVideoIE` `GabIE` `GaiaIE` `GameDevTVDashboardIE` `GameJoltCommunityIE` `GameJoltGameIE` `GameJoltGameSoundtrackIE` `GameJoltIE`

`GameJoltSearchIE` `GameJoltUserIE` `GameSpotIE` `GameStarIE` `GaskrankIE` `GazetaIE` `GediDigitalIE` `GenericIE` `GeniusIE` `GeniusLyricsIE`

`GermanupaIE` `GetCourseRuIE` `GetCourseRuPlayerIE` `GettrIE` `GettrStreamingIE` `GiantBombIE` `GlattvisionTVIE` `GlattvisionTVLiveIE` `GlattvisionTVRecordingsIE` `GlideIE`

`GlobalPlayerAudioEpisodeIE` `GlobalPlayerAudioIE` `GlobalPlayerLiveIE` `GlobalPlayerLivePlaylistIE` `GlobalPlayerVideoIE` `GloboArticleIE` `GloboIE` `GlomexEmbedIE` `GlomexIE` `GoDiscoveryIE`

`GoIE` `GoPlayIE` `GoProIE` `GoToStageIE` `GodResourceIE` `GodTubeIE` `GolemIE` `GoodGameIE` `GoogleDriveFolderIE` `GoogleDriveIE`

`GoogleSearchIE` `GraspopIE` `GronkhFeedIE` `GronkhIE` `GronkhVodsIE` `GrouponIE` `HBOIE` `HGTVComShowIE` `HGTVDeIE` `HGTVUsaIE`

`HRFernsehenIE` `HRTiIE` `HRTiPlaylistIE` `HSEProductIE` `HSEShowIE` `HTML5MediaEmbedIE` `HarpodeonIE` `HearThisAtIE` `HeiseIE` `HellPornoIE`

`HetKlokhuisIE` `HiDiveIE` `HistoricFilmsIE` `HistoryPlayerIE` `HistoryTopicIE` `HitRecordIE` `HollywoodReporterIE` `HollywoodReporterPlaylistIE` `HolodexIE` `HotNewHipHopIE`

`HotStarIE` `HotStarPrefixIE` `HotStarSeriesIE` `HrefLiRedirectIE` `HuajiaoIE` `HuffPostIE` `HungamaAlbumPlaylistIE` `HungamaIE` `HungamaSongIE` `HuyaLiveIE`

`HuyaVideoIE` `HypemIE` `HytaleIE` `IGNArticleIE` `IGNIE` `IGNVideoIE` `IHeartRadioIE` `IHeartRadioPodcastIE` `IPrimaCNNIE` `IPrimaIE`

`ITProTVCourseIE` `ITProTVIE` `ITVBTCCIE` `ITVIE` `IcareusIE` `IchinanaLiveClipIE` `IchinanaLiveIE` `IchinanaLiveVODIE` `IdagioAlbumIE` `IdagioPersonalPlaylistIE`

`IdagioPlaylistIE` `IdagioRecordingIE` `IdagioTrackIE` `IflixEpisodeIE` `IflixSeriesIE` `IlPostIE` `IltalehtiIE` `ImdbIE` `ImdbListIE` `ImgurAlbumIE`

`ImgurGalleryIE` `ImgurIE` `InaIE` `IncIE` `IndavideoEmbedIE` `InfoQIE` `InstagramIE` `InstagramIOSIE` `InstagramStoryIE` `InstagramTagIE`

`InstagramUserIE` `InternazionaleIE` `InvestigationDiscoveryIE` `IqAlbumIE` `IqIE` `IqiyiIE` `IslamChannelIE` `IslamChannelSeriesIE` `IsraelNationalNewsIE` `IviCompilationIE`

`IviIE` `IvideonIE` `IvooxIE` `IwaraIE` `IwaraPlaylistIE` `IwaraUserIE` `IxiguaIE` `JStreamIE` `JTBCIE` `JTBCProgramIE`

`JWPlatformIE` `JamendoAlbumIE` `JamendoIE` `JeuxVideoIE` `JioSaavnAlbumIE` `JioSaavnArtistIE` `JioSaavnPlaylistIE` `JioSaavnShowIE` `JioSaavnShowPlaylistIE` `JioSaavnSongIE`

`JojIE` `JoveIE` `KTHIE` `KakaoIE` `KalturaIE` `KankaNewsIE` `KaraoketvIE` `KatsomoIE` `KelbyOneIE` `Kenh14PlaylistIE`

`Kenh14VideoIE` `KhanAcademyIE` `KhanAcademyUnitIE` `KickClipIE` `KickClipsIE` `KickIE` `KickStarterIE` `KickVODIE` `KickVideosIE` `KickerIE`

`KikaIE` `KikaPlaylistIE` `KinoPoiskIE` `KnownDRMIE` `KnownLiabilityIE` `KnownPiracyIE` `KommunetvIE` `KompasVideoIE` `KrasViewIE` `Ku6IE`

`KukuluLiveIE` `KuwoAlbumIE` `KuwoCategoryIE` `KuwoChartIE` `KuwoIE` `KuwoMvIE` `KuwoSingerIE` `LA7IE` `LBRYChannelIE` `LBRYIE`

`LBRYPlaylistIE` `LCIIE` `LEGOIE` `LRTRadioIE` `LRTStreamIE` `LRTVODIE` `LSMLREmbedIE` `LSMLTVEmbedIE` `LSMReplayIE` `LaXarxaMesIE`

`LaracastsIE` `LaracastsPlaylistIE` `LastFMIE` `LastFMPlaylistIE` `LastFMUserIE` `LcpIE` `LcpPlayIE` `LeFigaroVideoEmbedIE` `LeFigaroVideoSectionIE` `LeIE`

`LePlaylistIE` `LearningOnScreenIE` `Lecture2GoIE` `LecturioCourseIE` `LecturioDeCourseIE` `LecturioIE` `LemondeIE` `LentaIE` `LiTVIE` `LibraryOfCongressIE`

`LibsynIE` `LifeEmbedIE` `LifeNewsIE` `LikeeIE` `LikeeUserIE` `LinkedInEventsIE` `LinkedInIE` `LinkedInLearningCourseIE` `LinkedInLearningIE` `Liputan6IE`

`ListenNotesIE` `LiveJournalIE` `LivestreamfailsIE` `LnkIE` `LocipoIE` `LocipoPlaylistIE` `LocoIE` `LoomFolderIE` `LoomIE` `LoveHomePornIE`

`LumniIE` `MBNIE` `MDRIE` `MGTVIE` `MLBArticleIE` `MLBIE` `MLBTVIE` `MLBVideoIE` `MLSSoccerIE` `MNetTVIE`

`MNetTVLiveIE` `MNetTVRecordingsIE` `MSNIE` `MTVIE` `MTVUutisetArticleIE` `MaarivIE` `MagellanTVIE` `MagentaMusikIE` `MailRuIE` `MailRuMusicIE`

`MailRuMusicSearchIE` `MainStreamingIE` `MangomoloLiveIE` `MangomoloVideoIE` `ManyVidsIE` `MaoriTVIE` `MarkizaIE` `MarkizaPageIE` `MassengeschmackTVIE` `MastersIE`

`MatchTVIE` `MatchiTVIE` `MaveChannelIE` `MaveIE` `MeWatchIE` `MedalTVIE` `MediaKlikkIE` `MediaStreamIE` `MediaWorksNZVODIE` `MediaiteIE`

`MedialaanIE` `MediasetIE` `MediasetShowIE` `MediasiteCatalogIE` `MediasiteIE` `MediasiteNamedCatalogIE` `MediciIE` `MegaTVComEmbedIE` `MegaTVComIE` `MegaphoneIE`

`MeipaiIE` `MelonVODIE` `MetacriticIE` `MicrosoftBuildIE` `MicrosoftEmbedIE` `MicrosoftLearnEpisodeIE` `MicrosoftLearnPlaylistIE` `MicrosoftLearnSessionIE` `MicrosoftMediusIE` `MindsChannelIE`

`MindsGroupIE` `MindsIE` `Mir24TvIE` `MirrativIE` `MirrativUserIE` `MirrorCoUKIE` `MixchArchiveIE` `MixchIE` `MixchMovieIE` `MixcloudIE`

`MixcloudPlaylistIE` `MixcloudUserIE` `MixlrIE` `MixlrRecoringIE` `MochaVideoIE` `MojevideoIE` `MonsterSirenHypergryphMusicIE` `MonstercatIE` `MotorsportIE` `MovieFapIE`

`MoviepilotIE` `MovingImageIE` `MuenchenTVIE` `MujRozhlasIE` `MurrtubeIE` `MurrtubeUserIE` `MuseAIIE` `MuseScoreIE` `MuxIE` `Mx3IE`

`Mx3NeoIE` `Mx3VolksmusikIE` `MxplayerIE` `MxplayerRedirectIE` `MxplayerSeasonIE` `MxplayerShowIE` `MySpaceAlbumIE` `MySpaceIE` `MySpassIE` `MyVideoGeIE`

`MyVidsterIE` `MzaaloIE` `N1InfoAssetIE` `N1InfoIIE` `NBAChannelIE` `NBAEmbedIE` `NBAIE` `NBAWatchCollectionIE` `NBAWatchEmbedIE` `NBAWatchIE`

`NBCIE` `NBCNewsIE` `NBCOlympicsIE` `NBCOlympicsStreamIE` `NBCSportsIE` `NBCSportsStreamIE` `NBCSportsVPlayerIE` `NBCStationsIE` `NDREmbedBaseIE` `NDREmbedIE`

`NDRIE` `NDTVIE` `NFBIE` `NFBSeriesIE` `NFHSNetworkIE` `NFLArticleIE` `NFLIE` `NFLPlusEpisodeIE` `NFLPlusReplayIE` `NHLIE`

`NJoyEmbedIE` `NJoyIE` `NOSNLArticleIE` `NPOIE` `NPOLiveIE` `NPORadioFragmentIE` `NPORadioIE` `NRKIE` `NRKPlaylistIE` `NRKRadioPodkastIE`

`NRKSkoleIE` `NRKTVDirekteIE` `NRKTVEpisodeIE` `NRKTVEpisodesIE` `NRKTVIE` `NRKTVSeasonIE` `NRKTVSeriesIE` `NRLTVIE` `NTSLiveIE` `NTVCoJpCUIE`

`NTVDeIE` `NTVRuIE` `NYTimesArticleIE` `NYTimesCookingIE` `NYTimesCookingRecipeIE` `NYTimesIE` `NZHeraldIE` `NZOnScreenIE` `NZZIE` `NascarClassicsIE`

`NateIE` `NateProgramIE` `NationalGeographicTVIE` `NaverIE` `NaverLiveIE` `NebulaChannelIE` `NebulaClassIE` `NebulaIE` `NebulaSeasonIE` `NebulaSubscriptionsIE`

`NekoHackerIE` `NestClipIE` `NestIE` `NetAppCollectionIE` `NetAppVideoIE` `NetEaseMusicAlbumIE` `NetEaseMusicDjRadioIE` `NetEaseMusicIE` `NetEaseMusicListIE` `NetEaseMusicMvIE`

`NetEaseMusicProgramIE` `NetEaseMusicSingerIE` `NetPlusTVIE` `NetPlusTVLiveIE` `NetPlusTVRecordingsIE` `NetzkinoIE` `NewgroundsIE` `NewgroundsPlaylistIE` `NewgroundsUserIE` `NewsPicksIE`

`NewsyIE` `NexxEmbedIE` `NexxIE` `NhkForSchoolBangumiIE` `NhkForSchoolProgramListIE` `NhkForSchoolSubjectIE` `NhkRadioNewsPageIE` `NhkRadiruIE` `NhkRadiruLiveIE` `NhkVodIE`

`NhkVodProgramIE` `NickIE` `NiconicoChannelIE` `NiconicoChannelPlusChannelLivesIE` `NiconicoChannelPlusChannelVideosIE` `NiconicoChannelPlusIE` `NiconicoHistoryIE` `NiconicoIE` `NiconicoLiveIE` `NiconicoPlaylistIE`

`NiconicoSeriesIE` `NiconicoUserIE` `NicovideoSearchDateIE` `NicovideoSearchIE` `NicovideoSearchURLIE` `NicovideoTagURLIE` `NinaProtocolIE` `NineCNineMediaIE` `NineGagIE` `NineNewsIE`

`NineNowIE` `NintendoIE` `NitterIE` `NobelPrizeIE` `NoicePodcastIE` `NonkTubeIE` `NoodleMagazineIE` `NovaEmbedIE` `NovaIE` `NovaPlayIE`

`NowCanalIE` `NownessIE` `NownessPlaylistIE` `NownessSeriesIE` `NozIE` `NprIE` `NubilesPornIE` `NuvidIE` `OCWMITIE` `ORFFM4StoryIE`

`ORFIPTVIE` `ORFONIE` `ORFPodcastIE` `ORFRadioIE` `OdnoklassnikiIE` `OfTVIE` `OfTVPlaylistIE` `OktoberfestTVIE` `OlympicsReplayIE` `OmnyfmIE`

`OmnyfmPlaylistIE` `OmnyfmShowIE` `On24IE` `OnDemandChinaEpisodeIE` `OnDemandKoreaIE` `OnDemandKoreaProgramIE` `OneFootballIE` `OneNewsNZIE` `OnePlacePodcastIE` `OnetChannelIE`

`OnetIE` `OnetMVPIE` `OnetPlIE` `OnsenIE` `OpenRecCaptureIE` `OpenRecChannelIE` `OpenRecChannelSearchIE` `OpenRecIE` `OpenRecMovieIE` `OpenRecPlaylistIE`

`OpencastIE` `OpencastPlaylistIE` `OsnatelTVIE` `OsnatelTVLiveIE` `OsnatelTVRecordingsIE` `OutsideTVIE` `OwnCloudIE` `PBSIE` `PBSKidsIE` `PGATourIE`

`PRXAccountIE` `PRXSeriesIE` `PRXSeriesSearchIE` `PRXStoriesSearchIE` `PRXStoryIE` `PacktPubCourseIE` `PacktPubIE` `PalcoMP3ArtistIE` `PalcoMP3IE` `PalcoMP3VideoIE`

`PandaTvIE` `PanoptoIE` `PanoptoListIE` `PanoptoPlaylistIE` `ParamountPressExpressIE` `ParlerIE` `ParliamentLiveUKIE` `ParlviewIE` `PartiLivestreamIE` `PartiVideoIE`

`PatreonCampaignIE` `PatreonIE` `PearVideoIE` `PeekVidsIE` `PeerTVIE` `PeerTubeIE` `PeerTubePlaylistIE` `PelotonIE` `PelotonLiveIE` `PerformGroupIE`

`PhilharmonieDeParisIE` `PhoenixIE` `PhotobucketIE` `PiaLiveIE` `PiaproIE` `PicartoIE` `PicartoVodIE` `PikselIE` `PinkbikeIE` `PinterestCollectionIE`

`PinterestIE` `PlatziCourseIE` `PlatziIE` `PlaySuisseIE` `PlayVidsIE` `PlayerFmIE` `PlaytvakIE` `PluralsightCourseIE` `PluralsightIE` `PlutoTVIE`

`PlyrEmbedIE` `PodbayFMChannelIE` `PodbayFMIE` `PodchaserIE` `PodomaticIE` `PokerGoCollectionIE` `PokerGoIE` `PolsatGoIE` `PolskieRadioAuditionIE` `PolskieRadioCategoryIE`

`PolskieRadioIE` `PolskieRadioLegacyIE` `PolskieRadioPlayerIE` `PolskieRadioPodcastIE` `PolskieRadioPodcastListIE` `PopcornTVIE` `PopcorntimesIE` `PornFlipIE` `PornHubIE` `PornHubPagedVideoListIE`

`PornHubPlaylistIE` `PornHubUserIE` `PornHubUserVideosUploadIE` `PornTopIE` `PornTubeIE` `PornboxIE` `PornerBrosIE` `PornoVoisinesIE` `PornoXOIE` `PornotubeIE`

`Pr0grammIE` `PrankCastIE` `PrankCastPostIE` `PremiershipRugbyIE` `PressTVIE` `ProjectVeritasIE` `PuhuTVIE` `PuhuTVSerieIE` `PyvideoIE` `QDanceIE`

`QQMusicAlbumIE` `QQMusicIE` `QQMusicPlaylistIE` `QQMusicSingerIE` `QQMusicToplistIE` `QQMusicVideoIE` `QingTingIE` `QuantumTVIE` `QuantumTVLiveIE` `QuantumTVRecordingsIE`

`QuotedHTMLIE` `R7ArticleIE` `R7IE` `RCSEmbedsIE` `RCSIE` `RCSVariousIE` `RCTIPlusIE` `RCTIPlusSeriesIE` `RCTIPlusTVIE` `RDSIE`

`RENTVArticleIE` `RENTVIE` `RTBFIE` `RTDocumentryIE` `RTDocumentryPlaylistIE` `RTL2IE` `RTLLuArticleIE` `RTLLuLiveIE` `RTLLuRadioIE` `RTLLuTeleVODIE`

`RTNewsIE` `RTPIE` `RTRFMIE` `RTSIE` `RTVCKalturaIE` `RTVCPlayEmbedIE` `RTVCPlayIE` `RTVEALaCartaIE` `RTVEAudioIE` `RTVELiveIE`

`RTVEProgramIE` `RTVETelevisionIE` `RTVSIE` `RTVSLOIE` `RTVSLOShowIE` `RadLiveChannelIE` `RadLiveIE` `RadLiveSeasonIE` `RadikoIE` `RadikoRadioIE`

`Radio1BeIE` `RadioCanadaAudioVideoIE` `RadioCanadaIE` `RadioDeIE` `RadioFranceIE` `RadioFranceLiveIE` `RadioFrancePodcastIE` `RadioFranceProfileIE` `RadioFranceProgramScheduleIE` `RadioJavanIE`

`RadioKapitalIE` `RadioKapitalShowIE` `RadioRadicaleIE` `RadioZetPodcastIE` `RaiCulturaIE` `RaiIE` `RaiNewsIE` `RaiPlayIE` `RaiPlayLiveIE` `RaiPlayPlaylistIE`

`RaiPlaySoundIE` `RaiPlaySoundLiveIE` `RaiPlaySoundPlaylistIE` `RaiSudtirolIE` `RayWenderlichCourseIE` `RayWenderlichIE` `RbgTumCourseIE` `RbgTumIE` `RbgTumNewCourseIE` `RedBullEmbedIE`

`RedBullIE` `RedBullTVIE` `RedBullTVRrnContentIE` `RedGifsIE` `RedGifsSearchIE` `RedGifsUserIE` `RedTubeIE` `RedditIE` `RestudyIE` `ReutersIE`

`ReverbNationIE` `RideHomeIE` `RinseFMArtistPlaylistIE` `RinseFMIE` `RockstarGamesIE` `RokfinChannelIE` `RokfinIE` `RokfinSearchIE` `RokfinStackIE` `RoosterTeethIE`

`RoosterTeethSeriesIE` `RottenTomatoesIE` `RoyaLiveIE` `RozhlasIE` `RozhlasVltavaIE` `RteIE` `RteRadioIE` `RtlNlIE` `RtmpIE` `RudoVideoIE`

`Rule34VideoIE` `RumbleChannelIE` `RumbleEmbedIE` `RumbleIE` `RuptlyIE` `RutubeChannelIE` `RutubeEmbedIE` `RutubeIE` `RutubeMovieIE` `RutubePersonIE`

`RutubePlaylistIE` `RutubeTagsIE` `RuutuIE` `RuvIE` `RuvSpilaIE` `S4CIE` `S4CSeriesIE` `SAKTVIE` `SAKTVLiveIE` `SAKTVRecordingsIE`

`SBSCoKrAllvodProgramIE` `SBSCoKrIE` `SBSCoKrProgramsVodIE` `SBSIE` `SPWNCrewIE` `SPWNIE` `SRGSSRIE` `SRGSSRPlayIE` `SRMediathekIE` `STVPlayerIE`

`SVTPageIE` `SVTPlayIE` `SVTSeriesIE` `SafariApiIE` `SafariCourseIE` `SafariIE` `SaitosanIE` `SaltTVIE` `SaltTVLiveIE` `SaltTVRecordingsIE`

`SampleFocusIE` `SangiinIE` `SangiinInstructionIE` `SapoIE` `SaucePlusChannelIE` `SaucePlusIE` `SchoolTVIE` `ScienceChannelIE` `Screen9IE` `ScreenRecIE`

`ScreencastIE` `ScreencastOMaticIE` `ScreencastifyIE` `ScrippsNetworksIE` `ScrippsNetworksWatchIE` `ScrolllerIE` `SejmIE` `SenIE` `SenalColombiaLiveIE` `SenateGovIE`

`SenateISVPIE` `ServusIE` `SevenPlusIE` `SexuIE` `SeznamZpravyArticleIE` `SeznamZpravyIE` `ShahidIE` `ShahidShowIE` `SharePointIE` `ShemarooMeIE`

`ShieyIE` `ShowRoomLiveIE` `ShowRoomVodIE` `ShugiinItvLiveIE` `ShugiinItvLiveRoomIE` `ShugiinItvVodIE` `SibnetEmbedIE` `SimplecastEpisodeIE` `SimplecastIE` `SimplecastPodcastIE`

`SinaIE` `SkebIE` `SkyItArteIE` `SkyItIE` `SkyItPlayerIE` `SkyItVideoIE` `SkyItVideoLiveIE` `SkyNewsAUIE` `SkyNewsArabiaArticleIE` `SkyNewsArabiaIE`

`SkyNewsIE` `SkyNewsStoryIE` `SkySportsIE` `SkySportsNewsIE` `SkylineWebcamsIE` `SlidesLiveIE` `SlideshareIE` `SlutloadIE` `SmotrimAudioIE` `SmotrimIE`

`SmotrimLiveIE` `SmotrimPlaylistIE` `SnapchatSpotlightIE` `SoftWhiteUnderbellyIE` `SohuIE` `SohuVIE` `SonyLIVIE` `SonyLIVSeriesIE` `SoundcloudEmbedIE` `SoundcloudIE`

`SoundcloudPlaylistIE` `SoundcloudRelatedIE` `SoundcloudSearchIE` `SoundcloudSetIE` `SoundcloudTrackStationIE` `SoundcloudUserIE` `SoundcloudUserPermalinkIE` `SoundgasmIE` `SoundgasmProfileIE` `SouthParkCoUkIE`

`SouthParkComBrIE` `SouthParkDeIE` `SouthParkDkIE` `SouthParkEsIE` `SouthParkIE` `SouthParkLatIE` `SovietsClosetIE` `SovietsClosetPlaylistIE` `SpankBangIE` `SpankBangPlaylistIE`

`SpiegelIE` `Sport5IE` `SportBoxIE` `SportDeutschlandIE` `SpreakerIE` `SpreakerShowIE` `SproutVideoIE` `StacommuLiveIE` `StacommuVODIE` `StagePlusVODConcertIE`

`StarTVIE` `StarTrekIE` `SteamCommunityBroadcastIE` `SteamCommunityIE` `SteamIE` `StoryFireIE` `StoryFireSeriesIE` `StoryFireUserIE` `StreaksIE` `StreamCZIE`

`StreamableIE` `StreetVoiceIE` `StripchatIE` `StudyflixIE` `SubsplashIE` `SubsplashPlaylistIE` `SubstackIE` `SunPornoIE` `SverigesRadioEpisodeIE` `SverigesRadioPublicationIE`

`SyfyIE` `SztvHuIE` `TBSIE` `TBSJPEpisodeIE` `TBSJPPlaylistIE` `TBSJPProgramIE` `TF1IE` `TFOIE` `TLCIE` `TMZIE`

`TNAFlixIE` `TNAFlixNetworkEmbedIE` `TOnlineIE` `TV24UAVideoIE` `TV2ArticleIE` `TV2DKBornholmPlayIE` `TV2DKIE` `TV2HuIE` `TV2HuSeriesIE` `TV2IE`

`TV4IE` `TV5MondePlusIE` `TV5UnisIE` `TV5UnisVideoIE` `TV8ItIE` `TV8ItLiveIE` `TV8ItPlaylistIE` `TVAIE` `TVANouvellesArticleIE` `TVANouvellesIE`

`TVCArticleIE` `TVCIE` `TVIPlayerIE` `TVN24IE` `TVNoeIE` `TVOpenGrEmbedIE` `TVOpenGrWatchIE` `TVPEmbedIE` `TVPIE` `TVPStreamIE`

`TVPVODSeriesIE` `TVPVODVideoIE` `TVPlayHomeIE` `TVPlayIE` `TVerIE` `TVerOlympicIE` `TagesschauIE` `TapTapAppIE` `TapTapAppIntlIE` `TapTapMomentIE`

`TapTapPostIntlIE` `TarangPlusEpisodesIE` `TarangPlusPlaylistIE` `TarangPlusVideoIE` `TassIE` `TeachableCourseIE` `TeachableIE` `TeacherTubeIE` `TeacherTubeUserIE` `TeachingChannelIE`

`TeamTreeHouseIE` `TeamcocoIE` `TechTVMITIE` `TedEmbedIE` `TedPlaylistIE` `TedSeriesIE` `TedTalkIE` `Tele13IE` `Tele5IE` `TeleBruxellesIE`

`TeleMBIE` `TeleQuebecEmissionIE` `TeleQuebecIE` `TeleQuebecLiveIE` `TeleQuebecSquatIE` `TeleQuebecVideoIE` `TeleTaskIE` `TelecaribePlayIE` `TelecincoIE` `TelegraafIE`

`TelegramEmbedIE` `TelemundoIE` `TelewebionIE` `TenPlayIE` `TenPlaySeasonIE` `TennisTVIE` `TestURLIE` `TheChosenGroupIE` `TheChosenIE` `TheGuardianPodcastIE`

`TheGuardianPodcastPlaylistIE` `TheHighWireIE` `TheInterceptIE` `ThePlatformFeedIE` `ThePlatformIE` `TheStarIE` `TheSunIE` `TheWeatherChannelIE` `TheaterComplexTownPPVIE` `TheaterComplexTownVODIE`

`ThisAmericanLifeIE` `ThisOldHouseIE` `ThisVidIE` `ThisVidMemberIE` `ThisVidPlaylistIE` `ThreeQSDNIE` `ThreeSpeakIE` `ThreeSpeakUserIE` `TikTokCollectionIE` `TikTokEffectIE`

`TikTokIE` `TikTokLiveIE` `TikTokSoundIE` `TikTokTagIE` `TikTokUserIE` `TikTokVMIE` `ToggleIE` `ToggoIE` `TokFMAuditionIE` `TokFMPodcastIE`

`ToonGogglesIE` `TouTvIE` `ToutiaoIE` `ToypicsIE` `ToypicsUserIE` `TravelChannelIE` `TrtCocukVideoIE` `TrtWorldIE` `TruNewsIE` `TrueIDIE`

`TruthIE` `Tube8IE` `TubeTuGrazIE` `TubeTuGrazSeriesIE` `TubiTvIE` `TubiTvShowIE` `TumblrIE` `TuneInEmbedIE` `TuneInPodcastEpisodeIE` `TuneInPodcastIE`

`TuneInShortenerIE` `TuneInStationIE` `TvigleIE` `TvoIE` `TvwIE` `TvwNewsIE` `TvwTvChannelsIE` `TweakersIE` `TwentyFourSevenSportsIE` `TwentyMinutenIE`

`TwentyThreeVideoIE` `TwitCastingIE` `TwitCastingLiveIE` `TwitCastingUserIE` `TwitchClipsIE` `TwitchCollectionIE` `TwitchStreamIE` `TwitchVideosClipsIE` `TwitchVideosCollectionsIE` `TwitchVideosIE`

`TwitchVodIE` `TwitterAmplifyIE` `TwitterBroadcastIE` `TwitterCardIE` `TwitterEventIE` `TwitterIE` `TwitterShortenerIE` `TwitterSpacesIE` `TxxxIE` `UDNEmbedIE`

`UFCTVIE` `UMGDeIE` `UOLIE` `URPlayIE` `USANetworkIE` `USATodayIE` `UdemyCourseIE` `UdemyIE` `UkColumnIE` `UlizaPlayerIE`

`UlizaPortalIE` `UnicodeBOMIE` `UnistraIE` `UnitedNationsWebTvIE` `UnityIE` `UplynkIE` `UplynkPreplayIE` `UrortIE` `UstreamChannelIE` `UstreamIE`

`UstudioEmbedIE` `UstudioIE` `VGTVIE` `VH1IE` `VHXEmbedIE` `VKIE` `VKPlayIE` `VKPlayLiveIE` `VKUserVideosIE` `VKWallPostIE`

`VODPlatformIE` `VPROIE` `VQQSeriesIE` `VQQVideoIE` `VRTIE` `VTMIE` `VTVGoIE` `VTVIE` `VTXTVIE` `VTXTVLiveIE`

`VTXTVRecordingsIE` `Varzesh3IE` `Vbox7IE` `VeoIE` `VevoIE` `VevoPlaylistIE` `ViMPPlaylistIE` `ViceArticleIE` `ViceIE` `ViceShowIE`

`VidLiiIE` `ViddlerIE` `VideaIE` `VideoKenPlayerIE` `VideoPressIE` `VideocampusSachsenIE` `VidflexIE` `VidioIE` `VidioLiveIE` `VidioPremierIE`

`VidlyIE` `VidsIoIE` `VidyardIE` `ViewLiftEmbedIE` `ViewLiftIE` `ViewSourceIE` `ViideaIE` `VimeoAlbumIE` `VimeoChannelIE` `VimeoEventIE`

`VimeoGroupsIE` `VimeoIE` `VimeoLikesIE` `VimeoOndemandIE` `VimeoProIE` `VimeoReviewIE` `VimeoUserIE` `VimeoWatchLaterIE` `ViouslyIE` `ViqeoIE`

`VisirIE` `ViuIE` `ViuOTTIE` `ViuOTTIndonesiaIE` `ViuPlaylistIE` `VocarooIE` `VoicyChannelIE` `VoicyIE` `VolejTVCategoryPlaylistIE` `VolejTVClubPlaylistIE`

`VolejTVIE` `VoxMediaIE` `VoxMediaVolumeIE` `VrSquareChannelIE` `VrSquareIE` `VrSquareSearchIE` `VrSquareSectionIE` `VrtNUIE` `WDRElefantIE` `WDRIE`

`WDRPageIE` `WNLIE` `WPPilotChannelsIE` `WPPilotIE` `WSJArticleIE` `WSJIE` `WWEIE` `WallaIE` `WalyTVIE` `WalyTVLiveIE`

`WalyTVRecordingsIE` `WashingtonPostArticleIE` `WashingtonPostIE` `WatIE` `WatchESPNIE` `WeTvEpisodeIE` `WeTvSeriesIE` `WeVidiIE` `WebOfStoriesIE` `WebOfStoriesPlaylistIE`

`WebcameraplIE` `WebcasterFeedIE` `WebcasterIE` `WeiboIE` `WeiboUserIE` `WeiboVideoIE` `WeiqiTVIE` `WeverseIE` `WeverseLiveIE` `WeverseLiveTabIE`

`WeverseMediaIE` `WeverseMediaTabIE` `WeverseMomentIE` `WhoWatchIE` `WhypIE` `WikimediaIE` `WimTVIE` `WimbledonIE` `WinSportsVideoIE` `WistiaChannelIE`

`WistiaIE` `WistiaPlaylistIE` `WordpressMiniAudioPlayerEmbedIE` `WordpressPlaylistEmbedIE` `WorldStarHipHopIE` `WrestleUniversePPVIE` `WrestleUniverseVODIE` `WyborczaPodcastIE` `WyborczaVideoIE` `WykopDigCommentIE`

`WykopDigIE` `WykopPostCommentIE` `WykopPostIE` `XHamsterEmbedIE` `XHamsterIE` `XHamsterUserIE` `XMinusIE` `XNXXIE` `XVideosIE` `XVideosQuickiesIE`

`XXXYMoviesIE` `XboxClipsIE` `XiaoHongShuIE` `XimalayaAlbumIE` `XimalayaIE` `XinpianchangIE` `YahooIE` `YahooJapanNewsIE` `YahooSearchIE` `YandexDiskIE`

`YandexMusicAlbumIE` `YandexMusicArtistAlbumsIE` `YandexMusicArtistTracksIE` `YandexMusicPlaylistIE` `YandexMusicTrackIE` `YandexVideoIE` `YandexVideoPreviewIE` `YapFilesIE` `YappyIE` `YappyProfileIE`

`YfanefaIE` `YleAreenaIE` `YouJizzIE` `YouNowChannelIE` `YouNowLiveIE` `YouNowMomentIE` `YouPornCategoryIE` `YouPornChannelIE` `YouPornCollectionIE` `YouPornIE`

`YouPornStarIE` `YouPornTagIE` `YouPornVideosIE` `YoukuIE` `YoukuShowIE` `YoutubeClipIE` `YoutubeConsentRedirectIE` `YoutubeFavouritesIE` `YoutubeHistoryIE` `YoutubeIE`

`YoutubeLivestreamEmbedIE` `YoutubeMusicSearchURLIE` `YoutubeNotificationsIE` `YoutubePlaylistIE` `YoutubeRecommendedIE` `YoutubeSearchIE` `YoutubeSearchURLIE` `YoutubeShortsAudioPivotIE` `YoutubeSubscriptionsIE` `YoutubeTabIE`

`YoutubeTruncatedIDIE` `YoutubeTruncatedURLIE` `YoutubeWatchLaterIE` `YoutubeWebArchiveIE` `YoutubeYtBeIE` `YoutubeYtUserIE` `ZDFChannelIE` `ZDFIE` `ZaikoETicketIE` `ZaikoIE`

`ZanIE` `ZapiksIE` `ZattooIE` `ZattooLiveIE` `ZattooMoviesIE` `ZattooRecordingsIE` `ZeeNewsIE` `ZenPornIE` `ZenYandexChannelIE` `ZenYandexIE`

`ZetlandDKArticleIE` `ZhihuIE` `ZingMp3AlbumIE` `ZingMp3ChartHomeIE` `ZingMp3ChartMusicVideoIE` `ZingMp3HubIE` `ZingMp3IE` `ZingMp3LiveRadioIE` `ZingMp3PodcastEpisodeIE` `ZingMp3PodcastIE`

`ZingMp3UserIE` `ZingMp3WeekChartIE` `ZoomClipsIE` `ZoomIE` `ZypeIE`


### Registry root URL tier direct_archive (1)

Owner `ingress::registry::direct_archive`

`archive.org`


### Registry root URL tier tier1_tube (129)

Owner `ingress::registry::tier1_tube`

`eporner.com` `pornhub.com` `pornhub.it` `pornhub.live` `pornhub.me` `pornhub.net` `pornhub.org` `pornhub.pro` `pornhub.tube` `pornhub.tv`

`pornhubpremium.com` `redtube.cc` `redtube.com` `redtube.de` `redtube.es` `redtube.fr` `redtube.it` `redtube.me` `redtube.net` `redtube.org`

`redtube.pl` `redtube.pro` `redtube.tube` `redtube.tv` `redtube.vip` `spankbang.com` `spankbang.party` `thumbzilla.com` `tube8.cc` `tube8.com`

`tube8.it` `tube8.org` `tube8.tube` `xhaccess.com` `xhadult.com` `xhamster.best` `xhamster.com` `xhamster.desi` `xhamster.me` `xhamster.org`

`xhamster1.desi` `xhamster11.desi` `xhamster12.com` `xhamster12.desi` `xhamster13.com` `xhamster14.desi` `xhamster15.desi` `xhamster16.desi` `xhamster17.com` `xhamster17.desi`

`xhamster18.com` `xhamster18.desi` `xhamster19.com` `xhamster19.desi` `xhamster2.com` `xhamster2.desi` `xhamster20.desi` `xhamster3.com` `xhamster3.desi` `xhamster4.com`

`xhamster4.desi` `xhamster40.desi` `xhamster41.desi` `xhamster42.desi` `xhamster43.desi` `xhamster44.desi` `xhamster45.desi` `xhamster46.desi` `xhamster49.com` `xhamster5.com`

`xhamster7.desi` `xhamster8.com` `xhamster8.desi` `xhchannel.com` `xhms.pro` `xhofficial.com` `xhopen.com` `xhreal.com` `xhspot.com` `xhstream.com`

`xhtotal.com` `xhvid.com` `xhwebsite.com` `xhwide.com` `xnxx.com` `xnxx.es` `xnxx.health` `xnxx.tv` `xnxx.xxx` `xnxx100.com`

`xnxx101.com` `xnxx103.com` `xnxx104.com` `xnxx105.com` `xnxx107.com` `xnxx108.com` `xnxx109.com` `xnxx111.com` `xnxx114.com` `xnxx115.com`

`xnxx116.com` `xnxx2.com` `xnxx20.com` `xnxx3.com` `xnxx40.com` `xnxx45.com` `xnxx59.com` `xnxx74.com` `xv-ru.com` `xvideos-ar.com`

`xvideos.com` `xvideos.es` `xvideos.in` `xvideos.tube` `xvideos2.com` `xvideos3.com` `xvideos4.com` `xvideos47.com` `xvideos5.com` `xvideos51.com`

`xvideos53.com` `xvideos61.com` `xvideos67.com` `xvideos74.com` `xvideos9.com` `xvideos91.com` `xvideos92.com` `youporn.com` `youporn.tube`


### Registry root URL tier tier2_pmvhaven (1)

Owner `ingress::registry::tier2_pmvhaven`

`pmvhaven.com`


### Registry root URL tier tier2_tube (493)

Owner `ingress::registry::tier2_tube`

`12milf.com` `3dhentai.tube` `3movs.com` `4tube.com` `7mmtv.sx` `8kmilfs.com` `8kteens.com` `91porny.com` `abchoes.com` `aflamaljins.com`

`ah-me.com` `aliensfuckedme.com` `allmatureporn.tv` `alotporn.com` `alphaporno.com` `amateur8.com` `amateurest.com` `amateurporn.me` `amateurtvx.com` `analacrobats.com`

`analbitching.com` `analporn.com` `analvids.com` `animationsxxx.com` `animesex.club` `anygay.com` `anysex.com` `anyshemale.com` `arabxn.com` `arporntube.com`

`asianporn.tube` `asianxxx.tv` `assfocused.com` `babes34.me` `babestare.com` `baddies.xxx` `ballsandboobs.com` `bdsmstreak.com` `beeg.click` `beeg.com`

`beeg.today` `beeg.tv` `bigassporn.tv` `bigassporni.com` `bigcocker.com` `bjchicks.com` `blacksexvideos.xxx` `blowjobit.com` `blowjobs.pro` `bravoerotica.net`

`bravoporn.com` `bravoteens.com` `buzz.porn` `cam4.com` `camwhores.tv` `cartoonporn.pro` `cartoonporn.tv` `celebsnudeworld.com` `celebsroulette.com` `chinesexxxporns.com`

`chinesexxxtube.com` `clicporn.com` `cougarpornic.com` `cremz.com` `cuckold69.com` `cuckoldsporn.com` `cumlouder.com` `daftsex.app` `daftsex.porn` `daftsextube.com`

`damplips.com` `danbooru.donmai.us` `danude.com` `deinesexfilme.com` `derpibooru.org` `desiporn.one` `dirtydirtyangels.com` `draftsex.porn` `drpornofilme.com` `drtuber.com`

`dyketube.com` `e621.net` `ebony8.com` `edgequeens.com` `efukt.com` `empflix.com` `epicgfs.com` `erogarga.com` `erome.boo` `erome.com`

`erome.tv` `eropornx.com` `eroprofile.com` `erosberry.com` `eroticbeauties.net` `faapy.com` `fapbraze.com` `fapdig.com` `fapello.com` `fapguru.com`

`feet9.com` `femdomhd.net` `femefun.com` `fetishshrine.com` `filmepornonline.org` `filmy69.pl` `finishhim.com` `fleshed.com` `fpo.xxx` `freeblackporn.net`

`freehdinterracialporn.in` `freeporn8.com` `freepornvideos.xxx` `freexcafe.com` `friskysluts.com` `fullporn.to` `fullxcinema.com` `fuq.com` `fuqqt.com` `furbooru.org`

`fux.com` `fyxxr.to` `gay0day.com` `gay3x.com` `gayboystube.com` `gayjuice.com` `gaymenring.com` `gayporn.name` `gaypornhd.com` `gayporno.fm`

`gayporntube.com` `gaytube.com` `gayxo.com` `gayxxxporns.com` `gelbooru.com` `gogonu.com` `gotporn.com` `halloporno.net` `handjobhub.com` `hanime.tv`

`hardsexvids.com` `hcbdsm.com` `hd-easyporn.com` `hdporn.net` `hdporn.video` `hdporner.me` `hdpornos.xxx` `hdporntube.xxx` `hdpornvideo.net` `hdpornvideo.xxx`

`hdpussy.xxx` `hdsex.org` `hdtube.porn` `heavy-r.com` `heavyfetish.com` `hellmoms.com` `hello.porn` `hentai-moon.com` `hentai0day.com` `hentaianime.tv`

`hentaicity.com` `hentaicloud.com` `hentaied.com` `hentaimovie.tv` `hentaiplay.net` `hentaiprno.com` `hentaisea.com` `hentaisex.tv` `hentaiworld.me` `hentaiworld.tv`

`heureporno.com` `highheelsporno.com` `himmangood.com` `hokagay.com` `homemoviestube.com` `homo.xxx` `hoodamateurs.com` `hornyfap.com` `hotamateurporn.com` `hothdsex.xxx`

`hotporn.tube` `hotscope.tv` `hotshag.com` `hqporn.xxx` `hqporner.com` `icegay.tv` `ikisoda.com` `interracialporn.xxx` `inxxx.com` `iwara.tv`

`japonporn.top` `javsiri.cc` `javx.org` `jizzonme.org` `just.xxx` `justthegays.com` `kaotic.com` `katestube.com` `kellyfind.com` `kisshentaiz.com`

`koloporno.com` `koreanpornmovie.com` `kusowanka.com` `kutjeporno.com` `leakgallery.com` `legitclips.com` `lesbian8.com` `lesbianporn8.net` `lesbians-porno.com` `letsporn.com`

`littv.com` `lovehomeporn.com` `machotube.tv` `manebooru.art` `manporn.xxx` `manyvids.com` `mature.nl` `megatube.xxx` `milffabrik.com` `milfporn.tube`

`milfporn8.net` `milftvx.com` `milfzr.com` `mixputaria.com` `modporn.com` `motherless.com` `moviefap.com` `mygaytube.com` `mylust.com` `mypornhere.com`

`naughtyhentai.com` `naughtymachinima.com` `noodlemagazine.com` `nu-bay.com` `nudevista.com` `nudez.com` `nuvid.com` `ohsesso.com` `ohsexfilm.com` `ok.porn`

`ok.xxx` `okxxx1.com` `onlygayvideo.com` `onlyrule34.com` `oppai.stream` `outdoorporn.one` `peekvids.com` `perfectgirls.xxx` `perfektdamen.co` `perkybabes.com`

`pervclips.com` `pinayflix.me` `playvids.com` `pokingblondes.com` `poldertube.nl` `porn-center.com` `porn-star.com` `porn.com` `porn00.org` `porn00.tv`

`porn102.com` `porn300.com` `porn7.xxx` `pornb.com` `pornbeaver.com` `pornblade.com` `porncake.com` `porncharlie.com` `porndd.com` `porndrake.com`

`porndroids.com` `pornekip.com` `pornenix.com` `pornerbros.com` `pornflip.com` `porngap.com` `porngem.com` `porngo.com` `pornhat.com` `pornhd.cc`

`pornhd.com` `pornhd.sex` `pornhd.tube` `pornhd.xxx` `pornid.tv` `pornid.xxx` `pornjam.com` `pornkai.com` `pornkickme.com` `pornmehd.com`

`pornmike.com` `pornobebe.com` `pornobrand.com` `pornodoido.com` `pornoente.net` `pornofisch.com` `pornoflix.com` `pornogemist.nl` `pornohammer.com` `pornoits.com`

`pornojon.com` `pornoklinge.com` `pornone.com` `pornorama.com` `pornoritze.com` `pornos4.com` `pornos5.top` `pornosusi.com` `pornovoisines.com` `pornozebra.com`

`pornpapa.com` `pornreels.tv` `pornrewind.com` `pornsack.com` `pornsexload.com` `porntommy.com` `porntop.com` `porntrex.com` `porntry.com` `pornv.org`

`pornv.xxx` `pornvider.com` `pornway.com` `pornwereld.com` `pornwex.tv` `pornwhite.com` `pornxxx.tv` `pornzone.com` `povgay.com` `projectvoyeur.com`

`publicsexhub.com` `punishbang.com` `rat.xxx` `realbooru.com` `recordbate.com` `redpornotube.com` `relax-sex.com` `relaxporn.net` `rexporn.pro` `rule34.paheal.net`

`rule34.tube` `rule34.us` `rule34.world` `rule34.xxx` `rule34.xyz` `rule34hentai.net` `rule34video.com` `ruleporn.com` `sakugabooru.com` `seemyporn.com`

`sensualgirls.org` `serviporno.com` `sex-filmleri.com` `sexente.com` `sexetag.com` `sexfilme.net` `sexfilmetube.net` `sexsaoy.com` `sextube.nl` `sextube.video`

`sextvx.com` `sexu.com` `sexvid.pro` `sexvid.ws` `sexvid.xxx` `sexvideo5.com` `sexvideo9.com` `sexvideos-hd.com` `sexvids.net` `sexvr.com`

`sfmcompile.club` `shameless.com` `shegg.com` `shemale-porno.com` `shemale6.com` `shemalestube.com` `shesfreaky.com` `shooshtime.com` `silkengirl.com` `slackholes.com`

`sleazyneasy.com` `slutload.com` `sunporno.com` `superporn.com` `swapsmut.com` `taboodude.com` `tabooporn.tv` `tabooporn.xxx` `tabootube.xxx` `taboovideos.tv`

`tantabus.ai` `tatbabes.com` `teenporn.tube` `teentvx.com` `teenxy.com` `tgirls.xxx` `thehun.net` `thetranny.com` `theyarehuge.com` `thisvid.com`

`thothub.is` `thothub.lol` `thothub.mx` `thothub.org` `thothub.ru` `thothub.to` `thothub.tube` `thothub.vip` `titanicporn.com` `titstvx.com`

`tnaflix.com` `tokyomotion.net` `transdoe.com` `transfap.com` `transflix.net` `trendyporn.com` `tubegalore.com` `tubepornlist.com` `tubev.sex` `tubewolf.com`

`twistedporn.com` `upyourdooper.com` `usersporn.com` `videoxxx.tv` `vikiporn.com` `vintageporn.tube` `vnxvideos.com` `voglioporno.com` `vporn.com` `vporno.tv`

`vrpornseek.com` `vrsmash.com` `watch-hentai.com` `watch-my-gf.com` `watchanime.video` `watchmygf.me` `watchporn.to` `wetsins.com` `wildfanny.com` `x-fetish.tube`

`x-video.tube` `x-x-x.video` `xbabe.com` `xbooru.com` `xcum.com` `xdporn.com` `xfreehd.com` `xgroovy.com` `xhand.net` `xlecx.one`

`xlilith.com` `xmegadrive.com` `xmegadrive.tv` `xmoviesforyou.com` `xozilla.com` `xpee.com` `xporntv.com` `xrares.com` `xshemale.tv` `xtits.com`

`xtoks.com` `xvideos-fr.com` `xvidioxx.com` `xxx-porn.net` `xxxasianporni.com` `xxxbunker.com` `xxxfiles.com` `xxxfollow.com` `xxxfucker.com` `xxxhomeporntube.com`

`xxxjepanporn.com` `xxxporn300.com` `xxxpornvideostube.org` `xxxshake.com` `xxxshemaleporn.com` `xxxtubeporni.com` `xxxvidso.com` `xxxvogue.net` `xxxymovies.com` `yesporn.vip`

`yespornplease.sexy` `yougoggle.com` `youhd-porn.com` `youjizz.com` `youramateurporn.com` `youramateurtube.com` `yourlesbians.com` `zbporn.com` `zbporn.tv` `zeenite.com`

`zenporn.com` `zzcartoon.com` `zzgays.com`


### Registry root URL tier tier3_kvs (114)

Owner `ingress::registry::tier3_kvs`

`camshows.tv` `camstreams.tv` `camwhores.adult` `camwhores.art` `camwhores.bar` `camwhores.best` `camwhores.biz` `camwhores.boo` `camwhores.bz` `camwhores.cc`

`camwhores.center` `camwhores.city` `camwhores.click` `camwhores.cloud` `camwhores.codes` `camwhores.company` `camwhores.cool` `camwhores.day` `camwhores.dev` `camwhores.digital`

`camwhores.earth` `camwhores.expert` `camwhores.fail` `camwhores.fans` `camwhores.film` `camwhores.fit` `camwhores.global` `camwhores.gold` `camwhores.guru` `camwhores.help`

`camwhores.id` `camwhores.in` `camwhores.info` `camwhores.io` `camwhores.lol` `camwhores.love` `camwhores.media` `camwhores.money` `camwhores.one` `camwhores.online`

`camwhores.pink` `camwhores.place` `camwhores.porn` `camwhores.pub` `camwhores.red` `camwhores.rest` `camwhores.review` `camwhores.rip` `camwhores.rocks` `camwhores.run`

`camwhores.services` `camwhores.sex` `camwhores.shop` `camwhores.show` `camwhores.social` `camwhores.store` `camwhores.stream` `camwhores.studio` `camwhores.support` `camwhores.team`

`camwhores.tech` `camwhores.tips` `camwhores.today` `camwhores.tools` `camwhores.top` `camwhores.trade` `camwhores.tube` `camwhores.vc` `camwhores.video` `camwhores.vip`

`camwhores.watch` `camwhores.website` `camwhores.wiki` `camwhores.work` `camwhores.ws` `camwhores.wtf` `camwhores.zone` `camwhoresbay.net` `camwhoresbay.org` `camwhoresbay.porn`

`camwhoresbay.sex` `camwhoresbay.tv` `fapbase.com` `hclips.com` `hdzog.com` `hdzog.tube` `hellporno.com` `hellporno.net` `hotmovs.com` `hotmovs.tube`

`inporn.com` `josporn.net` `manysex.com` `pervertium.com` `pornzog.com` `privatehomeclips.com` `shemalez.com` `squirting.world` `strip2.co` `theclassicporn.com`

`thegay.com` `tubedupe.com` `tubepornclassic.com` `txxx.com` `txxx.tube` `uiporn.com` `upornia.com` `upornia.tube` `vjav.com` `vjav.tube`

`voyeurhit.com` `voyeurhit.tube` `vxxx.com` `xozilla.xxx`


### Registry root URL tier tier4_social (2280)

Owner `ingress::registry::tier4_social`

`0ch.tv` `17.live` `1news.co.nz` `24tv.ua` `3cat.cat` `3sat.de` `5-tv.ru` `6abc.com` `7sur7.be` `810video.com`

`abc.net.au` `abc7news.com` `abcnews.go.com` `acast.com` `ace-deec.inspe-bretagne.fr` `acfun.cn` `adultswim.com` `aeon.co` `ai-stage1.ph-burgenland.at` `aipi.video`

`aitv.hulo.site` `all.electric.kitchen` `allav.me` `aloula.sba.sa` `altcensored.com` `alternatywa.fedihost.io` `alterscope.fr` `amc.com` `americastestkitchen.com` `amica.it`

`anarchy.tube` `anchor.fm` `andyrush.fedihost.io` `angelsoft.angellive.ru` `angeltales.angellive.ru` `ant1news.gr` `antenna.gr` `apathy.tv` `aperi.tube` `apertatube.net`

`aph.gov.au` `api.nexx.cloud` `api.simplecast.com` `apollo.lanofthedead.xyz` `app.idagio.com` `app.screencastify.com` `arc-a-7-cordes.fr` `archive.fosdem.org` `archive.hitness.club` `ardaudiothek.de`

`ardmediathek.de` `areena.yle.fi` `arhiiv.err.ee` `arkm.tv` `arnautube.castellvirtual.com` `arte.tv` `astrotube-ufe.obspm.fr` `astrotube.obspm.fr` `atlutd.com` `atresplayer.com`

`au.bbcollab.com` `audioboom.com` `audiodraft.com` `audius.co` `audycje.tokfm.pl` `aus.social` `austinfc.com` `autonomy.tube` `av.giplt.nl` `av.tib.eu`

`avone.me` `b23.tv` `bahry.com` `balkans.aljazeera.net` `ballhaus.media` `bandlab.com` `bark.video` `barrons.com` `battlepenguin.video` `bbc.co.uk`

`bbc.com` `beacon.tv` `beardedtek.net` `bedheadbernie.net` `bee-tube.fr` `bellestudio.org` `benslightofday.com` `bewegte-bilder.berlin` `bfmtv.com` `biblion.refchat.net`

`bideoak.argia.eus` `bideoak.zeorri.eus` `bideoteka.eus` `bigcitytv.de` `bilibili.com` `bilibili.tv` `blurt.media` `bndestem.nl` `bobine.ciebicyclette.fr` `bog.watch`

`bogmedia.org` `bonn.video` `boosty.to` `boxcast.tv` `bpb.de` `bravotv.com` `breitbart.com` `brioco.live` `brown.hosted.panopto.com` `bsky.app`

`buehne-ptube.channel.org` `buffalobills.com` `bundesliga.com` `bundestag.de` `buscemi-nowka-peertube.fedihost.io` `businessinsider.com` `c-tube.c-base.org` `c.im` `c3kurze.tv` `canal.bizarro.cc`

`canal.facil.services` `canalalpha.ch` `canalsurmas.es` `canard.tube` `canti.kmeuh.fr` `caseyandbros.walker.id` `cbc.ca` `cbsnews.com` `cbssports.com` `cctv.cntv.cn`

`cda.pl` `cdnapisec.kaltura.com` `cec-ptube.mpu.edu.mo` `cellebrite.com` `cfmontreal.com` `cfnumerique.tv` `charlierose.com` `chicagofirefc.com` `chilloutzone.net` `chzzk.naver.com`

`classe.iro.umontreal.ca` `classics.nascar.com` `clip.place` `clips.regenpfeifer.net` `clyp.it` `cnbc.com` `cnn.com` `codec.au` `coloradorapids.com` `columbuscrew.com`

`commons.wikimedia.org` `communitymedia.video` `content.haacksnetworking.org` `content.jwplatform.com` `content.wissen-ist-relevant.com` `cookingchanneltv.com` `cookscountry.com` `cooksillustrated.com` `coub.com` `coverr.co`

`craftsy.com` `crank.recoil.org` `creemoseducacioninclusiva.uma.es` `criticalpast.com` `crystalstream.mk16.de` `ctvnews.ca` `cuddly.tube` `cultureunplugged.com` `cumraci.tv` `curiositystream.com`

`d.tube` `dagbladet.no` `dai.ly` `dailymail.co.uk` `dailymotion.com` `dalek.zone` `dalliance.network` `dangly.parts` `datagueule.framasoft.org` `dbtg.tv`

`dctp.tv` `dcunited.com` `defcon.social` `democracynow.org` `den.wtf` `derby.fm` `deutschlandfunk.de` `di.se` `digitalcourage.video` `diler.tube`

`diode.zone` `dioxitube.com` `discovery.com` `disk.360.yandex.ru` `dissidencetv.video` `diynetwork.com` `djtv.es` `dr.dk` `dreamspace.video` `dreiecksnebel.alex-detsch.de`

`dresden.ratstv.com` `dud-video.inf.tu-dresden.de` `dudelike.wtf` `dumpert.nl` `duoplay.ee` `dvidshub.net` `dvojka.rozhlas.cz` `dw.com` `dzen.ru` `earthshiptv.nl`

`ebay.com` `edflix.nl` `egee.tv` `egghead.io` `eggs.mu` `elltube.gr` `eloquer.de` `eltrecetv.com.ar` `embed.cloudflarestream.com` `embed.cloudycdn.services`

`embed.crooksandliars.com` `embed.videodelivery.net` `emeryxp.fedihost.io` `env-0499245.wc.reclaim.cloud` `epidemicsound.com` `espertubo.eu` `ethnos.gr` `etube.cnull.net` `eu.bbcollab.com` `euskirchen.video`

`evuo.online` `exo.tube` `exode.me` `expressen.se` `exquisite.tube` `extra.cz` `facebook.com` `faf.watch` `fair.tube` `falkmx.ddns.net`

`fast.wistia.net` `fathom.video` `fau.tv` `fb.com` `fccincinnati.com` `fcdallas.com` `fedi.video` `fedimovie.com` `fediverse.tv` `fedtv.girolab.foo`

`fettube.org` `fightforinfo.com` `film.fjerland.no` `film.k-prod.fr` `film.node9.org` `filmarchiv.at` `filmon.com` `filmspace.lightcurvefilms.com` `fire.itwien.net` `flimmerstunde.moellus.net`

`flipboard.video` `fltr.media` `fontube.fr` `foodnetwork.com` `foodschmooze.org` `formula1.com` `foss.video` `fotogramas.politicaconciencia.org` `fox9.com` `foxnews.com`

`framatube.org` `francaisfacile.rfi.fr` `franceinfo.fr` `francetube.infojournal.fr` `francetvinfo.fr` `freedomtv.pro` `freetube.guomengyao.pw` `friprogramvarusyndikatet.tv` `fstube.net` `furries.tube`

`g1.globo.com` `gabtoken.noho.st` `gade.o-k-i.net` `gallaghertube.com` `gamejolt.com` `garr.tv` `gaskrank.tv` `ge.globo.com` `gegenstimme.tv` `gelderlander.nl`

`gem.cbc.ca` `germanupa.de` `gettr.com` `giphy.com` `glan.no` `globalplayer.com` `globoplay.globo.com` `gnulinux.tube` `goetterfunkentv.peertube-host.de` `gq.globo.com`

`greatview.video` `grypstube.uni-greifswald.de` `gultsch.video` `handcuffedgirls.me` `harpodeon.com` `hauntshadetube.nl` `hearthis.at` `hessenschau.de` `hitchtube.fr` `hitrecord.org`

`hive-tube.f5.htw-berlin.de` `homoplaza.tv` `hosers.isurf.ca` `houstondynamofc.com` `hpstube.fr` `hse.de` `html5-player.libsyn.com` `huya.com` `hypem.com` `hyperreal.tube`

`ibbwstream.schule-bw.de` `ici.radio-canada.ca` `iflix.com` `iframe.dacast.com` `iframe.mediadelivery.net` `ifunny.co` `igmetall-video.de` `iheart.com` `iheartpodcastnetwork.com` `iltalehti.fi`

`imgur.com` `imgur.io` `ina.fr` `indymotion.fr` `infoq.com` `instagr.am` `instagram.com` `intelligentia.tv` `intermiamicf.com` `internazionale.it`

`intratube-u25541.vm.elestio.app` `irrsinn.video` `itvplus.iiens.net` `jamendo.com` `jedynka.polskieradio.pl` `jiosaavn.com` `jnuk-peertube-u52747.vm.elestio.app` `jnuk.media` `joeltube.com` `johnydeep.net`

`joj.foundation` `jupiter.err.ee` `k-pop.22x22.ru` `kadras.live` `kaltura.com` `kick.com` `kika.de` `kinder.wdr.de` `kino.kompot.si` `kino.schuerz.at`

`kinowolnosc.pl` `kiwi.froggirl.club` `kodcast.com` `kolektiva.media` `kolektiva.social` `komitid.tv` `koreus.tv` `kotikoff.net` `kulturbanause.video` `kviz.leemoon.network`

`kyiv.tube` `la7play.it` `lafc.com` `lagalaxy.com` `lakupatukka.tunk.org` `lasteekraan.err.ee` `lbry.tv` `learn.microsoft.com` `leffler.video` `lego.com`

`leitv.it` `lemonkitune.com` `librepoop.de` `libretube.ru` `lightchannel.tv` `linkedin.com` `literatube.com` `live.oldskool.fi` `live.solari.com` `live.virtualabs.fr`

`live.zawiya.one` `livestreamfails.com` `loco.com` `logo.de` `lokalmedial.de` `lone.earth` `loom.com` `lostpod.space` `lounges.monster` `lrt.lt`

`lucarne.balsamine.be` `m.bbbdn.jp` `m4sport.hu` `magellantv.com` `makertube.net` `masters.com` `mastodon.cloud` `mastodon.de` `mastodon.social` `mastodon.top`

`mastox.eu` `matchi.tv` `mavofilms.video` `mbn.co.kr` `mdstrm.com` `medal.tv` `media.apc.org` `media.assassinate-you.net` `media.caladona.org` `media.ccc.de`

`media.chch.it` `media.cms.nova.cz` `media.commonshub.social` `media.cooleysekula.net` `media.crcsuchitoto.com` `media.drgnz.club` `media.emacsconf.org` `media.fade-to-black.eu` `media.freifunk.net` `media.fsfe.org`

`media.gzevd.de` `media.inno3.eu` `media.interior.edu.uy` `media.joj.sk` `media.kimbook.cc` `media.krashboyz.org` `media.neustadt-keller.de` `media.nolog.cz` `media.notfunk.radio` `media.nsh.is`

`media.opendigital.info` `media.outline.rocks` `media.privacyinternational.org` `media.repeat.is` `media.smz-ma.de` `media.tildefriends.net` `media.undeadnetwork.de` `media.vzst.nl` `media.xiph.org` `media.zat.im`

`medias.debrouillonet.org` `medias.pingbase.net` `mediasetinfinity.mediaset.it` `mediathek.archivumapertum.org` `mediathek.fs1.tv` `mediatn.cms.nova.cz` `megatv.com` `merci-la-police.fr` `meshtube.net` `metro.cz`

`mgtv.com` `micanal.encanarias.info` `minecraftvideos.net` `mirar.comun.red` `mirtube.ru` `mix.video` `mixch.tv` `mixkit.co` `mlb.com` `mlssoccer.com`

`mojevideo.sk` `monitor.grossermensch.eu` `monster-siren.hypergryph.com` `monstercat.com` `mosk.tube` `motube.online` `mov.spc.org` `movie.nael-brun.com` `mplayer.demouliere.eu` `ms.nf`

`muenchen.tv` `muku.dk` `murduk.thundercleess.com` `music.163.com` `mv.vannilla.org` `my.mail.ru` `mypeer.tube` `myspace.com` `mytube.kn-cloud.de` `mytube.pyramix.ca`

`n1info.rs` `n1info.si` `nadajemy.com` `nashvillesc.com` `nastub.cz` `nbcboston.com` `nbcnews.com` `nbcolympics.com` `ndr.de` `neat.tube`

`nebula.tv` `nekohacker.com` `neon.cybre.stream` `neshweb.tv` `new.godresource.com` `news.cctv.com` `news.cgtn.com` `newyorkredbulls.com` `nfhsnetwork.com` `nfl.com`

`nico.ms` `nicovideo.jp` `nightshift.minnix.dev` `nobelprize.org` `nova.rs` `novatube.net` `nowcanal.pt` `nowness.com` `npr.org` `nrk.no`

`nrksuper.no` `nrl.com` `nts.live` `ntv.ru` `nycfc.com` `nyltube.nylarea.com` `nytimes.com` `nzherald.co.nz` `ocfedtest.hosted.spacebear.ee` `odysee.com`

`odysee.tv` `oe1.orf.at` `oetube.service.tib.eu` `oglobo.globo.com` `ok.ru` `omny.fm` `omnycontent.com` `on-demand.wvia.org` `on.orf.at` `onair.sbs`

`ondemandkorea.com` `onefootball.com` `onenews.co.nz` `oneplace.com` `onlyeddie.net` `open.movie` `openbeelden.nl` `openmedia.edunova.it` `oplay.radiomercure.fr` `opsis.kyanos.one`

`orlandocitysc.com` `oslo.kommunetv.no` `ourtube.africa` `outcast.am` `outsidetv.com` `ovaltube.codinglab.ch` `oxygen.com` `p-js.efg-ober-ramstadt.de` `p.eertu.be` `p.efg-ober-ramstadt.de`

`p.lu` `p.nintendojo.fr` `p2b.drjpdns.com` `p2b3.n0tja.com` `pablo.tube` `pallenberg.video` `parliamentlive.tv` `partners.eqtube.org` `patreon.com` `pbs.kixe.org`

`pbs.org` `pbssocal.org` `pbvideo.ru` `peer.acidfog.com` `peer.adalta.social` `peer.madiator.cloud` `peer.mrschneeball.xyz` `peer.pvddhhnk.nl` `peer.raise-uav.com` `peer.tube`

`peer.tv` `peerate.fr` `peertube-ardlead-u29325.vm.elestio.app` `peertube-demo.lern.link` `peertube-ecogather-u20874.vm.elestio.app` `peertube-myvideos.de` `peertube-peertube.yovvpg.easypanel.host` `peertube.0011.lt` `peertube.020.pl` `peertube.10mn.space`

`peertube.1312.media` `peertube.1984.cz` `peertube.2026.nook-luebeck.de` `peertube.21314.de` `peertube.30p87.de` `peertube.9183672.xyz` `peertube.aegrel.ee` `peertube.alexdebosnia.eu` `peertube.alexma.top` `peertube.alpaga-libre.fr`

`peertube.amicale.net` `peertube.anasodon.com` `peertube.anduin.net` `peertube.anon-kenkai.com` `peertube.apo33.org` `peertube.apse-asso.fr` `peertube.arch-linux.cz` `peertube.archive.pocketnet.app` `peertube.arknet.media` `peertube.arnhome.ovh`

`peertube.art3mis.de` `peertube.artica.center` `peertube.astral0pitek.synology.me` `peertube.astrolabe.coop` `peertube.atilla.org` `peertube.atsuchan.page` `peertube.aukfood.net` `peertube.awit.at` `peertube.baptistentiel.nl` `peertube.baucum.me`

`peertube.bbrks.me` `peertube.be` `peertube.beeldengeluid.nl` `peertube.behostings.net` `peertube.bgeneric.net` `peertube.bgzashtita.es` `peertube.bildung-ekhn.de` `peertube.bingo-ev.de` `peertube.birner.cloud` `peertube.blablalinux.be`

`peertube.blindskeleton.one` `peertube.boc47.org` `peertube.boger.dev` `peertube.boomjacky.art` `peertube.brian70.tw` `peertube.bubuit.net` `peertube.bunseed.org` `peertube.busana.lu` `peertube.carmin.tv` `peertube.casually.cat`

`peertube.cevn.io` `peertube.ch` `peertube.chickenmunt.com` `peertube.chrskly.net` `peertube.chuggybumba.com` `peertube.cif.su` `peertube.cipherbliss.com` `peertube.civl.cc` `peertube.cloud.nerdraum.de` `peertube.cloud.sans.pub`

`peertube.cloud68.co` `peertube.cluster.wtf` `peertube.codeheap.dev` `peertube.communecter.org` `peertube.conangle.org` `peertube.cpy.re` `peertube.craftum.pl` `peertube.crazy-to-bike.de` `peertube.csparker.co.uk` `peertube.ctseuro.com`

`peertube.cube4fun.net` `peertube.cyber-tribal.com` `peertube.dair-institute.org` `peertube.dansu.org` `peertube.dc.pini.fr` `peertube.deadpilots.net` `peertube.debian.social` `peertube.demonix.fr` `peertube.designersethiques.org` `peertube.desmu.fr`

`peertube.dixvaha.com` `peertube.dk` `peertube.dngr.us` `peertube.doesstuff.social` `peertube.doronichi.com` `peertube.dsmouse.net` `peertube.duckarmada.moe` `peertube.dynlinux.io` `peertube.eom.dev` `peertube.eqver.se`

`peertube.ethibox.fr` `peertube.eticadigital.eu` `peertube.eu.org` `peertube.european-pirates.eu` `peertube.eus` `peertube.euskarabildua.eus` `peertube.evilmeow.com` `peertube.f-si.org` `peertube.familleboisteau.fr` `peertube.fediversity.eu`

`peertube.fenarinarsa.com` `peertube.ferox.cc` `peertube.fifthdread.com` `peertube.fourangrydachshunds.nohost.me` `peertube.foxfam.club` `peertube.fr` `peertube.freenet.ru` `peertube.funkfeuer.at` `peertube.futo.org` `peertube.gaialabs.ch`

`peertube.galasmayren.com` `peertube.gd-events.fr` `peertube.geekgalaxy.fr` `peertube.ghis94.ovh` `peertube.giftedmc.com` `peertube.giz.berlin` `peertube.graafschapcollege.nl` `peertube.grambo.fr` `peertube.gravitywell.xyz` `peertube.great-service.de`

`peertube.gsugambit.com` `peertube.guillaumeleguen.xyz` `peertube.guiofamily.fr` `peertube.gymnasium-ditzingen.de` `peertube.gyoo.ca` `peertube.hackerfoo.com` `peertube.hacktech.dev` `peertube.hameln.social` `peertube.hayes.software` `peertube.headcrashing.eu`

`peertube.heise.de` `peertube.helvetet.eu` `peertube.henrywithu.com` `peertube.heraut.eu` `peertube.hethapsishuis.nl` `peertube.hlpnet.dk` `peertube.home.x0r.fr` `peertube.immae.eu` `peertube.in.ua` `peertube.inparadise.se`

`peertube.interhop.org` `peertube.intrapology.com` `peertube.iridescent.nz` `peertube.iriseden.eu` `peertube.it-arts.net` `peertube.itsokayto.be` `peertube.jackbot.fr` `peertube.jackz.me` `peertube.jameszeng.work` `peertube.jarmvl.net`

`peertube.jimmy-b.se` `peertube.jmsquared.net` `peertube.joas.fr` `peertube.johntheserg.al` `peertube.jussak.net` `peertube.kaleidos.net` `peertube.kalua.im` `peertube.kat.directory` `peertube.katholisch.social` `peertube.kawateam.fr`

`peertube.keazilla.net` `peertube.keisanki.net` `peertube.kevinperelman.com` `peertube.kinob.be` `peertube.klaewyss.fr` `peertube.klemtu.ca` `peertube.kleph.eu` `peertube.komunomo.fr` `peertube.kuenet.ch` `peertube.kx.studio`

`peertube.laas.fr` `peertube.lab.how` `peertube.lacambre.be` `peertube.lagbag.com` `peertube.lagvoid.com` `peertube.lanterne-rouge.info` `peertube.latourbillonnante.fr` `peertube.laveinal.cat` `peertube.le-cem.com` `peertube.lebenswert.social`

`peertube.lhc.net.br` `peertube.libertus.duckdns.org` `peertube.libretic.fr` `peertube.lightnode.ru` `peertube.linagora.com` `peertube.linuxrocks.online` `peertube.liodie.fr` `peertube.livespotting.com` `peertube.local.tilera.xyz` `peertube.louisematic.site`

`peertube.ltnrkns.com` `peertube.luanti.ru` `peertube.luga.at` `peertube.lyceeconnecte.fr` `peertube.lyclpg.itereva.pf` `peertube.lykle.stellarhosted.com` `peertube.m2.nz` `peertube.macnemo.social` `peertube.magdowski.de` `peertube.magicstone.dev`

`peertube.makotoworkshop.org` `peertube.manalejandro.com` `peertube.marcelsite.com` `peertube.marienschule.de` `peertube.marud.fr` `peertube.mauve.haus` `peertube.mdg-hamburg.de` `peertube.meditationsteps.org` `peertube.metalbanana.net` `peertube.metalhorreur.fr`

`peertube.mgtow.pl` `peertube.miguelcr.me` `peertube.miniwue.de` `peertube.mit.edu` `peertube.mitikas.de` `peertube.monicz.dev` `peertube.monlycee.net` `peertube.mpu.edu.mo` `peertube.msal.ru` `peertube.musicstudio.pro`

`peertube.my2007.net` `peertube.mygaia.org` `peertube.nadeko.net` `peertube.naln1.ca` `peertube.nashitut.ru` `peertube.netlogon.dk` `peertube.netzbegruenung.de` `peertube.nextcloud.com` `peertube.nicolastissot.fr` `peertube.nightshvde.duckdns.org`

`peertube.nighty.name` `peertube.nomagic.uk` `peertube.nordicanimism.com` `peertube.nudecri.unicamp.br` `peertube.offerman.com` `peertube.officebot.io` `peertube.on6zq.be` `peertube.ontomy.tv` `peertube.opencloud.lu` `peertube.openculturas.org`

`peertube.openrightsgroup.org` `peertube.openstreetmap.fr` `peertube.org` `peertube.paahtimo.games` `peertube.paladyn.org` `peertube.palermo.nohost.me` `peertube.parenti.net` `peertube.paul42.de` `peertube.pcservice46.fr` `peertube.pineappleman.ynh.fr`

`peertube.piwalker.net` `peertube.pix-n-chill.fr` `peertube.pixnbits.de` `peertube.plataformess.org` `peertube.pnpde.social` `peertube.pogmom.me` `peertube.protagio.org` `peertube.public.cat` `peertube.pueseso.club` `peertube.qontinuum.space`

`peertube.quasarke.net` `peertube.r2.enst.fr` `peertube.r5c3.fr` `peertube.ra.no` `peertube.radres.xyz` `peertube.rainbowswingers.net` `peertube.redgate.tv` `peertube.researchinstitute.at` `peertube.rezel.net` `peertube.ronin.org.ua`

`peertube.rosariabooks.com` `peertube.rougevertbleu.tv` `peertube.rural-it.org` `peertube.s2s.video` `peertube.sarg.dev` `peertube.sbbz-luise.de` `peertube.scd31.com` `peertube.sciphy.de` `peertube.sct.pf` `peertube.se`

`peertube.securelab.eu` `peertube.seitendan.com` `peertube.semperpax.com` `peertube.sensin.eu` `peertube.servserv.net` `peertube.shadowfr69.eu` `peertube.shi4home.com` `peertube.shir.one` `peertube.sieprawski.pl` `peertube.simounet.net`

`peertube.sinistraverso.org` `peertube.sironi.xyz` `peertube.sjml.de` `peertube.skbpunk.de` `peertube.skorpil.cz` `peertube.slat.org` `peertube.smertrios.com` `peertube.snarkytechlab.com` `peertube.snyssen.be` `peertube.socinfo.fr`

`peertube.socleo.org` `peertube.solidev.net` `peertube.spv.sh` `peertube.stattzeitung.org` `peertube.staudt.bayern` `peertube.stream` `peertube.sushi.ynh.fr` `peertube.swarm.solvingmaz.es` `peertube.swiecanski.eu` `peertube.swrs.net`

`peertube.takeko.cyou` `peertube.tallulah.fi` `peertube.talnerds.de` `peertube.tech` `peertube.teftera.com` `peertube.terranout.mine.nu` `peertube.teutronic-services.de` `peertube.th3rdsergeevich.xyz` `peertube.tiennot.net` `peertube.tinksic.com`

`peertube.tn` `peertube.touhoppai.moe` `peertube.treffler.cloud` `peertube.tspu.ru` `peertube.turningheadsfilme.de` `peertube.tv` `peertube.un-ihe.org` `peertube.underworld.fr` `peertube.uno` `peertube.v1.root42.de`

`peertube.vapronva.pw` `peertube.vhack.eu` `peertube.videoformes.com` `peertube.viviers-fibre.net` `peertube.vladexa.xyz` `peertube.vlaki.cz` `peertube.watch` `peertube.we-keys.fr` `peertube.weidensees.net` `peertube.weiling.de`

`peertube.weindl.biz` `peertube.wheelsbot.dev` `peertube.wirenboard.com` `peertube.wivodaim.ch` `peertube.world` `peertube.wumato.de` `peertube.wvs.schule` `peertube.xn--gribschi-o4a.ch` `peertube.xwiki.com` `peertube.zalasur.media`

`peertube.zell-mbc.com` `peertube.zergy.net` `peertube.zerowasteplanet.com` `peertube.zmuuf.org` `peertube.zveronline.ru` `peertube2.assomption.bzh` `peertube2.cpy.re` `peertube3.cpy.re` `peertube322.pocketnet.app` `peertube33.ethibox.fr`

`peertube331.pocketnet.app` `peertube900.pocketnet.app` `peertubevdb.de` `peervideo.ru` `peripheria.video` `pfideo.pfriedma.org` `pgatour.com` `phijkchu.com` `philadelphiaunion.com` `philharmoniedeparis.fr`

`phoenixproject.group` `phpc.tv` `piaille.fr` `piapro.jp` `picarto.tv` `pin.it` `pinterest.at` `pinterest.ca` `pinterest.ch` `pinterest.cl`

`pinterest.co.in` `pinterest.co.uk` `pinterest.com` `pinterest.com.au` `pinterest.com.mx` `pinterest.de` `pinterest.dk` `pinterest.es` `pinterest.fr` `pinterest.ie`

`pinterest.it` `pinterest.jp` `pinterest.nl` `pinterest.nz` `pinterest.ph` `pinterest.pt` `pinterest.ru` `piraten.space` `piratentube.de` `pire.artisanlogiciel.net`

`play-my.video` `play.cotv.org.br` `play.dfri.se` `play.dotlan.net` `play.funk.net` `play.kontrabanda.net` `play.kth.se` `play.mittdata.se` `play.rejas.se` `player.cnevids.com`

`player.fm` `player.glomex.com` `player.maariv.co.il` `player.megaphone.fm` `player.mux.com` `player.piksel.tech` `player.simplecast.com` `player.zype.com` `players.brightcove.net` `playout.3qsdn.com`

`ploux.freeboxos.fr` `plus.nasa.gov` `po0.online` `pod.u-pec.fr` `pod.unistra.fr` `podcasts.apple.com` `podchaser.com` `polskieradio24.pl` `pon.tv` `pony.tube`

`portal.digilab.nfa.cz` `portal.knme.org` `posson.me` `praxis.tube` `prtb.komaniya.work` `prtb95.dhooge.fr` `prunedeprune.fr` `pt.bsuir.by` `pt.crystalsky.dev` `pt.erb.pw`

`pt.gogreenit.net` `pt.huegelstein.eu` `pt.ilyamikcoder.com` `pt.irnok.net` `pt.lnklnx.com` `pt.mezzo.moe` `pt.minhinprom.ru` `pt.netcraft.ch` `pt.oops.wtf` `pt.opensourceisawesome.com`

`pt.pube.tk` `pt.rikkalab.net` `pt.sarahgebauer.com` `pt.scrunkly.cat` `pt.thishorsie.rocks` `pt.xut.pl` `pt01.lehrerfortbildung-bw.de` `pt8.dev.cyber4edu.org` `ptb.ndu.wtf` `publicvideo.nl`

`puhutv.com` `punktube.net` `puppet.zone` `puptube.rodeo` `qingting.fm` `qtfm.cn` `qtube.qlyoung.net` `radiofrance.fr` `radiokierowcow.pl` `radiotv.lazarzamora.abyaya.la`

`rai.it` `raicultura.it` `raiders.com` `rainews.it` `raiplay.it` `raiplaysound.it` `rajith.network` `rankett.net` `raptube.antipub.org` `raveboy.messiah.cz`

`rctiplus.com` `reallibertymedia.xyz` `redd.it` `reddit.com` `redeglobo.globo.com` `redgifs.com` `refuznik.video` `regarder.sans.pub` `regardons.logaton.fr` `reverbnation.com`

`revolutionsoccer.net` `ribbit.pitools.org` `rinse.fm` `ritatube.ritacollege.be` `rokfin.com` `rottentomatoes.com` `rrgeorge.video` `rsl.com` `rss.art19.com` `rtd.rt.com`

`rtr.ch` `rts.ch` `rtve.es` `rtvs.sk` `rudo.video` `rumble.com` `runeclaw.net` `runtube.re` `rutube.ru` `saavn.com`

`sat7plus.org` `sc07.tv` `screencast.com` `screenrec.com` `see.ellipsenpark.de` `see.lab148.xyz` `seka.pona.la` `sen.com` `senate.gov` `sermons.luctorcrc.org`

`servustv.com` `sfba.social` `sfba.video` `share.tube` `shemaroome.com` `sjearthquakes.com` `skeptikon.fr` `skilltech.tube` `skiptube.redskip.sbs` `smartcity.tube`

`snipesearch.video` `sonyliv.com` `sooplive.co.kr` `sooplive.com` `soundcloud.com` `soundersfc.com` `soundgasm.net` `sovietscloset.com` `sovran.video` `spectra.video`

`spiegel.de` `spitzohrs.tv` `spook.tube` `sportingkc.com` `sports.cntv.cn` `spreaker.com` `sr-mediathek.de` `srf.ch` `st.fdel.moe` `stl1988.peertube-host.de`

`store.steampowered.com` `stream.22x22.ru` `stream.antv.abyaya.la` `stream.biovisata.lt` `stream.conesphere.cloud` `stream.cz` `stream.edmonson.kyschools.us` `stream.elven.pw` `stream.gigaohm.bio` `stream.homelab.gabb.fr`

`stream.housatonic.live` `stream.ilc.upd.edu.ph` `stream.indieagora.com` `stream.litera.tools` `stream.messerli.ch` `stream.new` `stream.nuemedia.se` `stream.rlp-media.de` `stream.udk-berlin.de` `stream.uxd.uni-bamberg.de`

`stream.vrse.be` `streamable.com` `streamarchive.manicphase.me` `streams.bitmovin.com` `streamsource.video` `streetvoice.com` `studio.lrnz.it` `studyflix.de` `stvr.sk` `subscribeto.me`

`supremecourt.gov` `sv.jvideos.top` `svs.gsfc.nasa.gov` `svtplay.se` `swannrack.tv` `syfy.com` `systemofchips.net` `t.me` `taclive.takeachance.studio` `tankie.tube`

`taptap.cn` `taptap.io` `tarchivist.drjpdns.com` `tbh.co-shaoghal.net` `teachertube.com` `teamcoco.com` `teamtreehouse.com` `techhub.social` `techlore.tv` `ted.com`

`telebaern.tv` `telemundoarizona.com` `televisie.planb.coop` `televizeseznam.cz` `tempbeefgoofing.fedihost.io` `tenor.com` `testube.distrilab.fr` `the-re-bind-io-podcast.simplecast.com` `thecool.tube` `theepochtimes.com`

`thehighwire.com` `thenewoil.tv` `theroyalwhee.video` `thevoid.video` `tiktok.com` `tiktube.com` `tilvids.com` `timbers.com` `titannebula.com` `tmz.com`

`toobnix.org` `torontofc.ca` `toutiao.com` `trailers.ddigest.com` `travelchannel.com` `trentontube.trentonhoshiko.com` `trtcocuk.net.tr` `tube-action-educative.apps.education.fr` `tube-arts-lettres-sciences-humaines.apps.education.fr` `tube-cycle-2.apps.education.fr`

`tube-cycle-3.apps.education.fr` `tube-education-physique-et-sportive.apps.education.fr` `tube-enseignement-professionnel.apps.education.fr` `tube-institutionnel.apps.education.fr` `tube-langues-vivantes.apps.education.fr` `tube-maternelle.apps.education.fr` `tube-numerique-educatif.apps.education.fr` `tube-sciences-technologies.apps.education.fr` `tube.4e6a.ru` `tube.absturz.net`

`tube.aetherial.xyz` `tube.alado.space` `tube.alff.xyz` `tube.alphonso.fr` `tube.anjara.eu` `tube.app.srv5.at` `tube.aquilenet.fr` `tube.arthack.nz` `tube.articfox.cc` `tube.asmu.ru`

`tube.asulia.fr` `tube.attyc.de` `tube.azbyka.ru` `tube.balamb.fr` `tube.baraans-corner.de` `tube.beit.hinrichs.cc` `tube.benzo.online` `tube.bigpicture.watch` `tube.bishoptech.dedyn.io` `tube.bit-friends.de`

`tube.bitsnbytes.dev` `tube.bitwaves.de` `tube.blackneon.net` `tube.blueben.net` `tube.boneste.ch` `tube.bsd.cafe` `tube.bstly.de` `tube.buchstoa-tv.at` `tube.calculate.social` `tube.cara.news`

`tube.cchgeu.ru` `tube.chach.org` `tube.chaoszone.tv` `tube.chaun14.fr` `tube.chispa.fr` `tube.cms.garden` `tube.cnr.it` `tube.collver.biz` `tube.communia.org` `tube.contactsplus.live`

`tube.cosmicflow.space` `tube.crapaud-fou.org` `tube.cyano.at` `tube.dahedo.de` `tube.dddug.in` `tube.destiny.boats` `tube.devwithzachary.com` `tube.diagonale.org` `tube.dirt.social` `tube.distrilab.fr`

`tube.doortofreedom.org` `tube.drimplausible.com` `tube.dt-miet.ru` `tube.edufor.me` `tube.eggmoe.de` `tube.elemac.fr` `tube.emy.world` `tube.engagetv.com` `tube.ericwaetke.de` `tube.erzbistum-hamburg.de`

`tube.extinctionrebellion.fr` `tube.f3a.net` `tube.fantastic-rolls.fr` `tube.fdn.fr` `tube.fede.re` `tube.fediverse.at` `tube.felinn.org` `tube.feministech.eu.org` `tube.fiveart.at` `tube.flokinet.is`

`tube.foi.hr` `tube.foxarmy.org` `tube.freiheit247.de` `tube.friloux.me` `tube.froth.zone` `tube.fstpn.eu` `tube.fsx.one` `tube.fulda.social` `tube.funfacts.de` `tube.funil.de`

`tube.futuretic.fr` `tube.g4rf.net` `tube.gaiac.io` `tube.gen-europe.org` `tube.ghk-academy.info` `tube.gi-it.de` `tube.golemmedicine.tech` `tube.grap.coop` `tube.graz.social` `tube.grin.hu`

`tube.gryf-kujawy.pl` `tube.guilwen.fr` `tube.gummientenmann.de` `tube.hadan.social` `tube.hamakor.org.il` `tube.hamdorf.org` `tube.helpsolve.org` `tube.hoga.fr` `tube.homecomputing.fr` `tube.hunter.camera`

`tube.hunterjozwiak.com` `tube.hurjala.fi` `tube.illustietor.com` `tube.informatique.u-paris.fr` `tube.inlinestyle.it` `tube.interhacker.space` `tube.interior.edu.uy` `tube.isambard.social` `tube.jeena.net` `tube.kai-stuht.com`

`tube.kaiserflur.de` `tube.kansanvalta.org` `tube.kdy.ch` `tube.keithsachs.com` `tube.kenfm.de` `tube.kersnikova.org` `tube.kh-berlin.de` `tube.kher.nl` `tube.kicou.info` `tube.kjernsmo.net`

`tube.kla.tv` `tube.kockatoo.org` `tube.kotocoop.org` `tube.kotur.org` `tube.koweb.fr` `tube.kx-home.su` `tube.lab.nrw` `tube.labus.life` `tube.leetdreams.ch` `tube.leshley.ca`

`tube.libre.gal` `tube.liftedpixel.net` `tube.linkse.media` `tube.logidroflex.com` `tube.loping.net` `tube.maddesjg.social` `tube.magaflix.fr` `tube.martins-almeida.com` `tube.mathe.social` `tube.matheor.com`

`tube.mc-thomas3.de` `tube.mcld.eu` `tube.me.jon-e.net` `tube.mfraters.net` `tube.mgppu.ru` `tube.midwaytrades.com` `tube.miltank.club` `tube.moep.tv` `tube.moment.at` `tube.moncollege-valdoise.fr`

`tube.move-it-online.net` `tube.nekoden.fr` `tube.nestor.coop` `tube.nicfab.eu` `tube.nogafa.org` `tube.nopescope.ch` `tube.nox-rhea.org` `tube.nuages.cloud` `tube.numerique.gouv.fr` `tube.nx-pod.de`

`tube.octaplex.net` `tube.oisux.org` `tube.onlinekirche.net` `tube.opentech-auc.org` `tube.org.il` `tube.otter.sh` `tube.p2p.legal` `tube.p3x.de` `tube.parinux.org` `tube.penzberg.me`

`tube.picasoft.net` `tube.pilgerweg-21.de` `tube.pmj.rocks` `tube.polytech-reseau.org` `tube.pompat.us` `tube.portes-imaginaire.org` `tube.portitzer.de` `tube.public.apolut.net` `tube.pustule.org` `tube.raccoon.quest`

`tube.ramforth.net` `tube.rdan.net` `tube.rebellion.global` `tube.reseau-canope.fr` `tube.reszka.org` `tube.retronerd.at` `tube.revertron.com` `tube.rfc1149.net` `tube.rhythms-of-resistance.org` `tube.risedsky.ovh`

`tube.rooty.fr` `tube.rsi.cnr.it` `tube.sador.me` `tube.safegrow.eu` `tube.sasek.tv` `tube.schule.social` `tube.sebastix.social` `tube.sector1.fr` `tube.sekretaerbaer.net` `tube.sheepfreak.freeddns.org`

`tube.shela.nu` `tube.sinux.pl` `tube.solidairesfinancespubliques.org` `tube.solidcharity.net` `tube.sp-codes.de` `tube.spb.ru` `tube.spottedturtle.info` `tube.ssh.club` `tube.steffo.cloud` `tube.swee.codes`

`tube.switch.ch` `tube.systerserver.net` `tube.t-dose.org` `tube.taker.fr` `tube.taz.de` `tube.tchncs.de` `tube.techniverse.net` `tube.teckids.org` `tube.the-morpheus.de` `tube.thechangebook.org`

`tube.theplattform.net` `tube.thierrytalbert.fr` `tube.tilera.xyz` `tube.timmofto.dev` `tube.tinfoil-hat.net` `tube.todon.eu` `tube.transgirl.fr` `tube.traydent.info` `tube.trender.net.au` `tube.tylerdavis.xyz`

`tube.ullihome.de` `tube.undernet.uy` `tube.unif.app` `tube.utzer.de` `tube.verysocial.nl` `tube.vikezor.click` `tube.villejuif.fr` `tube.virtuelle-ph.at` `tube.vocedemos.org` `tube.vrpnet.org`

`tube.waag.org` `tube.webcontact.de` `tube.whatsgoingdom.de` `tube.whytheyfight.com` `tube.xn--baw-joa.social` `tube.xrtv.nl` `tube.yahweasel.com` `tube.yourdata.network` `tube.zala-aero.com` `tube.zendit.digital`

`tube4.apolut.net` `tubedu.org` `tubefree.org` `tubitv.com` `tubocatodico.bida.im` `tubular.tube` `tubulus.openlatin.org` `tueb.telent.net` `tun.in` `tunein.com`

`tutos-video.atd16.fr` `tututu.tube` `tuvideo.txs.es` `tv.404again.com` `tv.adn.life` `tv.anarchy.bg` `tv.atmx.ca` `tv.cctv.com` `tv.cuates.net` `tv.dilstories.com`

`tv.dromeadhere.media` `tv.dyne.org` `tv.filmfreedom.net` `tv.gaya.vision` `tv.hs3.pl` `tv.jtbc.co.kr` `tv.kiba.be` `tv.kobold-cave.eu` `tv.lalalatvchannel.com` `tv.lumbung.space`

`tv.maechler.cloud` `tv.manuelmaag.de` `tv.nate.com` `tv.naturceredigion.cymru` `tv.navi.social` `tv.nizika.tv` `tv.nrksuper.no` `tv.pirati.cz` `tv.ruesche.de` `tv.santic-zombie.ru`

`tv.sohu.com` `tv.solarpunk.land` `tv.speleo.mooo.com` `tv.terrapreta.org.br` `tv.undersco.re` `tv.ursal.nl` `tv.volktech.online` `tvanouvelles.ca` `tvc.ru` `tvculturaviva.org.br`

`tviplayer.iol.pt` `tvo.org` `tvopen.gr` `tvox.ru` `tvp.pl` `twitch.tv` `twitter.com` `u2be.ovh` `ucc.cloud.panopto.eu` `ufasofilmebi.net`

`uk.flerf.to` `ultimedia.com` `uncast.net` `unisa.au.panopto.com` `universal-music.de` `unknownportal.com` `urbanists.video` `urplay.se` `urskola.se` `ursulablicklevideoarchiv.com`

`utopist.com` `utsa.hosted.panopto.com` `utube.ro` `uvp-kleinezeitung.sf.apa.at` `uvp-rma.sf.apa.at` `uvp.apa.at` `v.basspistol.org` `v.idtech.space` `v.keven.fyi` `v.kretschmann.social`

`v.mbius.io` `v.ocsf.in` `v.qq.com` `v.rakow.pl` `v.redd.it` `v1.smartit.nu` `vamzdis.group.lt` `varis.tv` `vbox7.com` `veoh.com`

`vhs.absturztau.be` `vhsky.cz` `viaggi.corriere.it` `vid.amat.us` `vid.beesbuzz.biz` `vid.cthos.dev` `vid.cult9.xyz` `vid.fbxl.net` `vid.freedif.org` `vid.hspoz.pl`

`vid.ly` `vid.mattedwards.org` `vid.mawuki.de` `vid.meow.boutique` `vid.mkp.ca` `vid.northbound.online` `vid.pathsecho.quest` `vid.pretok.tv` `vid.prometheus.systems` `vid.samtripoli.com`

`vid.shadowkat.net` `vid.sofita.noho.st` `vid.suqu.be` `vid.theender.net` `vid.tstoll.me` `vid.ttwsyfree.org` `vid.y-y.li` `vid.zeroes.ca` `videa.hu` `videakid.hu`

`video-api.wsj.com` `video.1146.nohost.me` `video.2bpencil.online` `video.383.su` `video.9wd.eu` `video.abraum.de` `video.adamwilbert.com` `video.adf.xyz` `video.administrieren.net` `video.admtz.fr`

`video.ados.accoord.fr` `video.adullact.org` `video.airikr.me` `video.akk.moe` `video.aktualne.cz` `video.alaskapublic.org` `video.aldeapucela.org` `video.alpinechain.xyz` `video.altertek.org` `video.amassaro.eu`

`video.amiga-ng.org` `video.anaproy.nl` `video.anartist.org` `video.angrynerdspodcast.nl` `video.aokami.codelib.re` `video.app.nexedi.net` `video.aptv.org` `video.apz.fi` `video.aria.dog` `video.arnes.si`

`video.asgardius.company` `video.asonix.dog` `video.asturias.red` `video.atkin.engineer` `video.audiovisuel-participatif.org` `video.azpbs.org` `video.bashdays.ru` `video.basinpbs.org` `video.benedetta.com.br` `video.benetou.fr`

`video.bilecik.edu.tr` `video.bl.ag` `video.blast-info.fr` `video.blender.org` `video.blinkyparts.com` `video.blois.fr` `video.blueline.mg` `video.botconf.eu` `video.canadiancivil.com` `video.canc.at`

`video.cat-jump.xyz` `video.catgirl.biz` `video.cats-home.net` `video.causa-arcana.com` `video.chainagnostic.org` `video.chasmcity.net` `video.chbmeyer.de` `video.chobycat.com` `video.chomps.you` `video.citizen4.eu`

`video.clairemedeiros.com` `video.cnil.fr` `video.cnnumerique.fr` `video.cnr.it` `video.coales.co` `video.codefor.de` `video.colibris-outilslibres.org` `video.collectifpinceoreilles.com` `video.comune.trento.it` `video.consultatron.com`

`video.coop` `video.copinmalin.top` `video.corriere.it` `video.cptv.org` `video.crem.in` `video.csc49.fr` `video.d20.social` `video.davduf.net` `video.davidsterry.com` `video.demorose.me`

`video.dhamdomum.ynh.fr` `video.diachron.net` `video.digisprong.be` `video.discountbucketwarehouse.com` `video.dlearning.nl` `video.dnfi.no` `video.dragoncat.org` `video.drcassone.com` `video.dresden.network` `video.dronegeneration.xyz`

`video.echelon.pl` `video.echirolles.fr` `video.edu.nl` `video.eerlijkdigitaalonderwijs.nl` `video.eientei.org` `video.eksploracja.org.pl` `video.elbacho.de` `video.eleuthera.it` `video.elfhosted.com` `video.ellijaymakerspace.org`

`video.emergeheart.info` `video.europalestine.com` `video.exon.name` `video.expiredpopsicle.com` `video.explorewilder.com` `video.fabriquedelatransition.fr` `video.fassberg.app` `video.fc2.com` `video.fedi.bzh` `video.fedi.ovh`

`video.fedihost.co` `video.feep.org` `video.firehawk-systems.com` `video.fiskur.ru` `video.fj25.de` `video.floor9.com` `video.folkdata.se` `video.foofus.com` `video.fox-romka.ru` `video.foxnews.com`

`video.franzgraf.de` `video.fraxoweb.com` `video.fredix.xyz` `video.fuss.bz.it` `video.gamerstavern.online` `video.gangneux.net` `video.gemeinde-pflanzen.net` `video.genky.duckdns.org` `video.ggalenko.ru` `video.glomex.com`

`video.gofer.social` `video.golem.de` `video.gpb.org` `video.graine-pdl.org` `video.grayarea.org` `video.gresille.org` `video.gustavlindqvist.se` `video.hacklab.fi` `video.hammons.llc` `video.hardlimit.com`

`video.heathenlab.net` `video.hikamers.net` `video.holosapiens.earth` `video.holtwick.de` `video.home.thomsen-jones.dk` `video.hoou.de` `video.hspv.nrw.de` `video.huffingtonpost.it` `video.idahoptv.org` `video.ideastream.org`

`video.igem.org` `video.igloo.hosting` `video.immenhofkinder.social` `video.index.ngo` `video.indianapublicmedia.org` `video.infiniteloop.tv` `video.infinito.nexus` `video.internet-czas-dzialac.pl` `video.iphodase.fr` `video.ipng.ch`

`video.irem.univ-paris-diderot.fr` `video.ironsysadmin.com` `video.itsmy.social` `video.jacen.moe` `video.jadin.me` `video.janastu.org` `video.jeffmcbride.net` `video.joostrekveld.net` `video.k2pk.com` `video.kamloops.social`

`video.katehildenbrand.com` `video.kayzoka.net` `video.kbtc.org` `video.kcostv.org` `video.keet.org` `video.kenh14.vn` `video.kenw.org` `video.kera.org` `video.klrn.org` `video.kmos.org`

`video.kms.social` `video.kopp-verlag.de` `video.kpbs.org` `video.kqed.org` `video.krwg.org` `video.ksps.org` `video.kuba-orlik.name` `video.kultur-b-digital.de` `video.lacalligramme.fr` `video.lala.ovh`

`video.lanceurs-alerte.fr` `video.landtag.ltsh.de` `video.lasentinella.gelocal.it` `video.lastampa.it` `video.latavernedejohnjohn.fr` `video.latribunedelart.com` `video.laurahargreaves.com` `video.lavolte.net` `video.leiwand.space` `video.lemediatv.fr`

`video.lern.link` `video.lernado-base.ru` `video.lhed.fr` `video.liberta.vip` `video.linc.systems` `video.linux.it` `video.linuxmatters.net` `video.linuxtrent.it` `video.livecchi.cloud` `video.lolihouse.top`

`video.lono.space` `video.lowtechlab.org` `video.lpb.org` `video.lptv.org` `video.lqdn.fr` `video.lunago.net` `video.lundi.am` `video.lw1.at` `video.lykledevries.nl` `video.macver.org`

`video.manu.quebec` `video.marcocappato.it` `video.marcorennmaus.de` `video.mariorojo.es` `video.martin-riedl.de` `video.mateuaguilo.com` `video.matomocamp.org` `video.medienzentrum-harburg.de` `video.megaphone.news` `video.mendoresist.org`

`video.mentallyinterruptedplus.com.au` `video.metaccount.de` `video.miekeroth.org` `video.mikepj.dev` `video.millironx.com` `video.mipla.ch` `video.mobile-adenum.fr` `video.mondoweiss.net` `video.monsieurbidouille.fr` `video.motoreitaliacarlonegri.it`

`video.mountainlake.org` `video.mpbonline.org` `video.mpei.ru` `video.mpt.tv` `video.mttv.it` `video.mugoreve.fr` `video.mundodesconocido.com` `video.musilogue.com` `video.mxtthxw.art` `video.na-prostem.si`

`video.ndqsphub.org` `video.neliger.com` `video.neondystopia.world` `video.nest.com` `video.nesven.eu` `video.ngi.eu` `video.niboe.info` `video.nikau.io` `video.nintendolesite.com` `video.no707.space`

`video.nomadische-erzaehlkunst.de` `video.notizlab.de` `video.nstr.no` `video.nyc` `video.off-investigation.fr` `video.offgridcom.net` `video.oh14.de` `video.olos311.org` `video.omniatv.com` `video.onjase.quebec`

`video.openriver.net` `video.opensourcesociety.net` `video.openstudio.su` `video.optv.org` `video.osgeo.org` `video.ourcommon.cloud` `video.outputarts.com` `video.pa3weg.nl` `video.passageenseine.fr` `video.patiosocial.es`

`video.pavel-english.ru` `video.pba.org` `video.pbshawaii.org` `video.pcf.fr` `video.pcgaldo.com` `video.pioneer.org` `video.ploss-ra.fr` `video.podur.org` `video.pop.coop` `video.procolix.eu`

`video.pronkiewicz.pl` `video.publicspaces.net` `video.qlub.social` `video.querdenken-711.de` `video.quibcoding.fr` `video.qutic.com` `video.r3s.nrw` `video.radiodar.ru` `video.raft-network.one` `video.rastapuls.com`

`video.rcs.it` `video.reimu.info` `video.relaypub.net` `video.repubblica.it` `video.resolutions.it` `video.retroedge.tech` `video.revlibertaire.com` `video.rhizome.org` `video.rijnijssel.nl` `video.riquy.dev`

`video.rmpbs.org` `video.root66.net` `video.rs-einrich.de` `video.rubdos.be` `video.sabatino.cloud` `video.sadmin.io` `video.sadrarin.com` `video.sanin.dev` `video.sbo.systems` `video.scetv.org`

`video.seasonsofjason.com` `video.sebastien-dupire.info` `video.selea.se` `video.sethgoldstein.me` `video.sharebright.net` `video.shig.de` `video.sidh.bzh` `video.silex.me` `video.simoneviaggiatore.com` `video.simplex-software.ru`

`video.sky.it` `video.smokeyou.org` `video.snug.moe` `video.software-fuer-engagierte.de` `video.sorokin.music` `video.sos-info-88.fr` `video.sotamedia.org` `video.staging.blender.org` `video.starysacz.um.gov.pl` `video.stevesworld.co`

`video.strathspey.org` `video.strona-czynna.pl` `video.stws.co.uk` `video.stwst.at` `video.sudden.ninja` `video.sueneeuniverse.cz` `video.systems.cogsys.wiai.uni-bamberg.de` `video.taboulisme.com` `video.taskcards.eu` `video.technicalartservices.xyz`

`video.tedomum.net` `video.telemillevaches.net` `video.teqqy.de` `video.terrestris.nl` `video.thepolarbear.co.uk` `video.thinktv.org` `video.thoshis.net` `video.tierslieux.re` `video.tkz.es` `video.tmmd.club`

`video.triplea.fr` `video.trollmandsforeningen.dk` `video.tsundere.love` `video.turbo-kermis.fr` `video.tv.adobe.com` `video.twentythree.net` `video.unige.it` `video.uriopss-pdl.fr` `video.ustim.ru` `video.ut0pia.org`

`video.uweb.ch` `video.valleypbs.org` `video.valme.io` `video.veen.world` `video.vegaspbs.org` `video.veloma.org` `video.versammeln-antirassismus.org` `video.vhs.social` `video.vide.li` `video.violoncello.ch`

`video.voiceover.bar` `video.vyzu.net` `video.wakkeren.nl` `video.wcmu.org` `video.wcny.org` `video.wcte.tv` `video.wedu.org` `video.westernreservepublicmedia.org` `video.wfsu.org` `video.wfwa.org`

`video.wfyi.org` `video.wgbh.org` `video.wgcu.org` `video.wgvu.org` `video.whut.org` `video.whyy.org` `video.will.illinois.edu` `video.windfluechter.org` `video.witf.org` `video.wkar.org`

`video.wkno.org` `video.wkyupbs.org` `video.wlrn.org` `video.wlvt.org` `video.wmht.org` `video.wnin.org` `video.wnit.org` `video.wnpt.org` `video.wordpress.com` `video.worteks.com`

`video.wosu.org` `video.woub.org` `video.wpsu.org` `video.wqpt.org` `video.writeas.org` `video.wskg.org` `video.wtcitv.org` `video.wtjx.org` `video.wtvi.org` `video.wucftv.org`

`video.wuft.org` `video.wxxi.org` `video.wyomingpbs.org` `video.xorp.hu` `video.zeitung.social` `video.zonawarpa.it` `video.zonepl.net` `video2.jigmedatse.com` `videoarchive.wawax.info` `videocampus.sachsen.de`

`videohaven.com` `videolectures.net` `videomachine.eu` `videomedia.ntrx.top` `videomensoif.ynh.fr` `videopress.com` `videos-libr.es` `videos-passages.huma-num.fr` `videos.2mg.club` `videos.abudu.garden`

`videos.adhocmusic.com` `videos.alamaisondulibre.org` `videos.alexhyett.com` `videos.apprendre-delphi.fr` `videos.ardmoreleader.com` `videos.avency.de` `videos.b4tech.org` `videos.capitoledulibre.org` `videos.cassidypunchmachine.com` `videos.cemea.org`

`videos.coletivos.org` `videos.conferences-gesticulees.net` `videos.coopix.eu` `videos.courat.fr` `videos.danksquad.org` `videos.devteams.at` `videos.disiere.social` `videos.domainepublic.net` `videos.draculo.net` `videos.elenarossini.com`

`videos.engs.am` `videos.enisa.europa.eu` `videos.erg.be` `videos.evoludata.com` `videos.explain-it.org` `videos.fairetilt.co` `videos.fb3i.fr` `videos.figucarolina.org` `videos.foundmediaarchive.com` `videos.fsci.in`

`videos.gainorway.com` `videos.gamercast.net` `videos.gamolf.fr` `videos.geo-ict.nl` `videos.gianmarco.gg` `videos.globenet.org` `videos.gnieh.org` `videos.hack2g2.fr` `videos.homeserverhq.com` `videos.ijug.eu`

`videos.ikacode.com` `videos.im.allmendenetz.de` `videos.irrelevant.me.uk` `videos.iut-orsay.fr` `videos.jacksonchen666.com` `videos.joelavalos.me` `videos.john-livingston.fr` `videos.joinmastodon.org` `videos.kaz.bzh` `videos.keyedlimepie.org`

`videos.koumoul.com` `videos.lacontrevoie.fr` `videos.laliguepaysdelaloire.org` `videos.lasuite.coop` `videos.lescommuns.org` `videos.leslionsfloorball.fr` `videos.libervia.org` `videos.librescrum.org` `videos.livewyre.org` `videos.lukazeljko.xyz`

`videos.luke.killarny.net` `videos.maitregeek.eu` `videos.metschkoll.de` `videos.mgnosv.org` `videos.miliukhin.xyz` `videos.minifiddlers.org` `videos.miolo.org` `videos.myclassiccarblog.com` `videos.nerdout.online` `videos.netwaver.xyz`

`videos.noeontheend.com` `videos.notnapoleon.net` `videos.nunesdennis.me` `videos.oeta.tv` `videos.olfsoftware.fr` `videos.opensource-experts.com` `videos.pair2jeux.tube` `videos.parleur.net` `videos.pcorp.us` `videos.phegan.live`

`videos.poweron.dk` `videos.projets-libres.org` `videos.qwast-gis.com` `videos.rampin.org` `videos.ranjithvenkatesh.com` `videos.realnephestate.xyz` `videos.renematter.se` `videos.rights.ninja` `videos.ritimo.org` `videos.sabbai.one`

`videos.scanlines.xyz` `videos.shendrick.net` `videos.shift-friends.community` `videos.shmalls.pw` `videos.side-ways.net` `videos.solomon.tech` `videos.soyuzkerman.net` `videos.spacebar.ca` `videos.squat.net` `videos.stackgui.de`

`videos.supertuxkart.net` `videos.sutcliffe.xyz` `videos.tbqdrn.de` `videos.tcit.fr` `videos.testimonia.org` `videos.thegreenwizard.win` `videos.thinkerview.com` `videos.toromedia.com` `videos.triceraprog.fr` `videos.triplebit.net`

`videos.trom.tf` `videos.trucs-de-developpeur-web.fr` `videos.tusnio.me` `videos.ubuntu-paris.org` `videos.upr.fr` `videos.utsukta.org` `videos.v4rg.io` `videos.wikilibriste.fr` `videos.yesil.club` `videos.yeswiki.net`

`videoteca.ibict.br` `videoteca.kenobit.it` `videotheque.uness.fr` `videotvlive.nemethstarproductions.eu` `videowisent.maw.best` `viditube.site` `vidlii.com` `vids.lesbianunix.dev` `vids.roshless.me` `vids.stary.pc.pl`

`vids.tekdmn.me` `vidyard.com` `vidz.dou.bet` `vigilante.tv` `vimeo.com` `vimeopro.com` `virtual-girls-are.definitely-for.me` `visir.is` `viste.pt` `vk.com`

`vk.ru` `vkplay.live` `vkvideo.ru` `vn.jvideos.top` `vocaroo.com` `vod.communitybroadcasting.uk` `vod.jtbc.co.kr` `vod.newellijay.tv` `vod.sooplive.com` `vods.198x.eu`

`vods.moonbunny.cafe` `volej.tv` `vstation.hsu.edu.hk` `vulgarisation-informatique.fr` `vv.rdgx.fr` `washingtonpost.com` `watch.2mr.social` `watch.cetconnect.org` `watch.cloudflarestream.com` `watch.easttennesseepbs.org`

`watch.easya.solutions` `watch.eeg.cl.cam.ac.uk` `watch.imthehumanoid.xyz` `watch.kpts.org` `watch.ktwu.org` `watch.linuxrenaissance.com` `watch.makearmy.io` `watch.monerotalk.live` `watch.montanapbs.org` `watch.nuked.social`

`watch.ocaml.org` `watch.opb.org` `watch.otherwise.one` `watch.owncast.online` `watch.revolutionize.social` `watch.sdpb.org` `watch.softinio.com` `watch.tacticaltech.org` `watch.thechosen.tv` `watch.traubeminze.xyz`

`watch.weanimatethings.com` `watch.weta.org` `watch.wliw.org` `watch.wpbstv.org` `watch.wqed.org` `watch.wsiu.org` `wave.rozhlas.cz` `wdrmaus.de` `weare.dcnh.tv` `weather.com`

`webofstories.com` `webtv.univ-lille.fr` `webtv.vandoeuvre.net` `weibo.cn` `weibo.com` `weverse.io` `whitecapsfc.com` `whyp.it` `widemus.de` `wideo.fedika.pl`

`winsports.co` `wistia.com` `wiwi.video` `wnmuvideo.nmu.edu` `woodland.video` `worldofvids.com` `wtfayla.com` `wuma.vc` `www2.univ-sba.dz` `www3.nhk.or.jp`

`wyborcza.pl` `wysokieobcasy.pl` `x.com` `ximalaya.com` `xn--6sclm5c.net` `xn--fsein-zqa5f.xn--nead-na-bhfinleog-hpb.ie` `xxivproduction.video` `yaba.bayliss.ai` `yaktube.yakhub.com.tr` `yappy.media`

`yawawi.com` `yfanefa.com` `yiny.org` `youix.com` `youreporter.it` `youtu.be` `youtube-nocookie.com` `youtube.com` `ysm.info` `yt.orokoro.ru`

`yuitobe.wikiwiki.li` `zapiks.com` `zapiks.fr` `zappiens.br` `zdf.de` `zdfheute.de` `zen.yandex.ru` `zensky-pj.com` `zentube.org` `zhihu.com`


### Registry root URL tier tier5_bunkr (32)

Owner `ingress::registry::tier5_bunkr`

`balbums.st` `bunkr.ac` `bunkr.at` `bunkr.ax` `bunkr.bi` `bunkr.black` `bunkr.by` `bunkr.cat` `bunkr.ci` `bunkr.cm`

`bunkr.cr` `bunkr.cx` `bunkr.fi` `bunkr.li` `bunkr.lv` `bunkr.media` `bunkr.ph` `bunkr.pk` `bunkr.ps` `bunkr.pw`

`bunkr.red` `bunkr.ru` `bunkr.si` `bunkr.site` `bunkr.sk` `bunkr.sx` `bunkr.tv` `bunkr.ws` `bunkrr.fi` `bunkrr.su`

`bunkrr.xyz` `bunkrrr.org`


### Registry root URL tier tier5_coomer (3)

Owner `ingress::registry::tier5_coomer`

`coomer.party` `coomer.st` `coomer.su`


### Registry root URL tier tier5_filehost (9)

Owner `ingress::registry::tier5_filehost`

`chibisafe.app` `cyberfile.me` `drive.google.com` `dropbox.com` `k.koyu.space` `mediafire.com` `safe.moe` `sendvid.com` `turbo.cr`


### Registry root URL tier tier5_filester (4)

Owner `ingress::registry::tier5_filester`

`filester.gg` `filester.me` `filester.sh` `filester.si`


### Registry root URL tier tier5_gofile (1)

Owner `ingress::registry::tier5_gofile`

`gofile.io`


### Registry root URL tier tier5_kemono (3)

Owner `ingress::registry::tier5_kemono`

`kemono.cr` `kemono.party` `kemono.su`


### Registry root URL tier tier5_pixeldrain (3)

Owner `ingress::registry::tier5_pixeldrain`

`pixeldrain.com` `pixeldrain.dev` `pixeldrain.net`
