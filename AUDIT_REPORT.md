# Executive Summary

This document presents a comprehensive, evidence-driven forensic code audit of the **Enc-v2** video transcoding and distribution bot (https://github.com/ammmae2312/Enc-v2). The audit was performed directly against the repository at commit `ffbaf2244a2f3db8b9cfaaab0e9e55c640d896b7` on branch `main`.

### Objective
The primary engineering objective of this audit is to resolve the fundamental architectural tension in Telegram media bots:
> **"How do we make this bot as fast as possible while minimizing unnecessary Telegram API pressure and FloodWait risk, WITHOUT slowing down actual Telegram media downloads and uploads?"**

### Key Forensic Insights & Call Graph Verification
1. **Media-Plane vs. Control-Plane Dichotomy**:
   Telegram distinguishes binary file streaming (`upload.GetFile`, `upload.SaveFilePart`, `upload.SaveBigFilePart`) from control-plane RPCs (`messages.editMessage`, `messages.sendMessage`, `users.getUsers`, `channels.getMessages`). The production log messages:
   ```text
   [pyro] Waiting for 1 seconds before continuing (required by "upload.GetFile")
   [pyro] Waiting for 2 seconds before continuing (required by "upload.GetFile")
   ```
   represent **native MTProto server-side chunk pacing** on chunked file downloads. When Pyrogram requests 1MB chunks at 20-30 MB/s, Telegram data centers throttle chunk delivery with 1-2 second delays. Pyrogram handles this internally within `sleep_threshold` (configured to 600s) without failing the download. This MUST NOT be wrapped in a concurrency semaphore; doing so would serialize chunk transfers and severely degrade throughput.

2. **Call Graph Reality vs. Prior Assumptions (The `dl_helpers` Modulo Bug)**:
   A previous investigation claimed that `progress_for_pyrogram` in `bot/workers/downloaders/dl_helpers.py` (`round(diff % 10.00) == 0`) was the "primary trigger of severe Telegram account rate limiting". Forensic call graph tracing reveals this finding was inaccurate:
   - `dl_helpers.progress_for_pyrogram` is ONLY passed inside `download2()` (`dl_helpers.py:98`).
   - `download2()` is only invoked by `cache_dl()` (`dl_helpers.py:237`) as `await download2(dl, file)` without a `message` argument.
   - Line 81 of `download2()` executes `if not message: return asyncio.create_task(pyro.download_media(message=file, file_name=dl))`.
   - `dl_helpers.progress_for_pyrogram` is **never invoked in production**. Active downloads execute via `Downloader.start()` in `bot/workers/downloaders/download.py:176`, which uses `Downloader.progress_for_pyrogram` (already throttled to 8.0s and gated with `tg_gate.execute`).
   - However, the prior investigation completely missed active ungated progress loops in `progress_for_aria2` and `progress_for_qbit` in `download.py:550-569` and `653-672`, which do bypass `tg_gate` and execute uncoordinated recursive FloodWait retries!

3. **Critical Upload FloodWait Blindness**:
   In `bot/workers/uploaders/upload.py:126-135`, `upload_video()` fails to catch `pyro_errors.FloodWait`. Since `conf.UAV` defaults to `True` (Upload As Video), video uploads encountering a transient 2-10s rate limit are caught by `except Exception:`, fail permanently, and fail to inform `tg_gate`.

4. **Multi-Session RPC Exhaustion & Redundant Telethon Polling**:
   - In `bot/workers/encoders/encode.py:353`, `async with self.client.action(self.event.chat_id, action):` sends a Telethon chat action RPC every 4 seconds continuously throughout multi-hour FFmpeg encodes (~900 calls/hr) with zero user utility.
   - In `bot/utils/bot_utils.py:488-490`, `post_to_tgph()` executes `await tele.get_me()` TWICE sequentially on every completed transcode, bypassing `tg_gate.get_cached_me()`.
   - In `bot/utils/queue_utils.py:84`, `get_queue_msg()` issues direct uncached `pyro.get_users()` calls for all queued users on every `/queue` command.

---

# Repository State

- **Repository Root**: `c:\Users\Ammar\Desktop\Enc-v2`
- **Git Branch**: `main`
- **Current HEAD SHA**: `ffbaf2244a2f3db8b9cfaaab0e9e55c640d896b7`
- **Remote `origin/main` SHA**: `ffbaf2244a2f3db8b9cfaaab0e9e55c640d896b7`
- **Commit Alignment**: Fully synchronized with remote `origin/main`.
- **Working Tree State**:
  - Tracked cache artifact `__pycache__/test_db.cpython-312-pytest-9.0.2.pyc` unstaged/removed from index via `git rm --cached`.
  - `.gitignore` updated to ignore `ffmpeg.txt` and scratch artifacts.
  - Test suite passes cleanly: 127 passed in 12.05s on Python 3.11.15.
- **Runtime Entry Points**:
  - Primary Application: `python3 -m bot` (`bot/__main__.py`)
  - Shell Runner: `run.sh`
  - Docker Updates: `srun.sh` / `scripts/update_docker.py`
  - Maintenance: `update.py`, `encode_banned.py`
- **Deployment Profiles**:
  - Docker: Ubuntu 22.04 with custom static FFmpeg master build, qBittorrent, Aria2.
  - Railway: Containerized execution with external torrent daemons disabled.

---

# Architecture Map

```
                             [TELEGRAM MTPROTO NETWORK]
                             /                        \
            MEDIA PLANE (Pyrogram)               CONTROL PLANE (Telethon / Pyrogram)
            - download_media (1MB chunks)         - commands (/start, /queue, /leech)
            - reply_video / reply_document        - status messages & progress edits
            - native MTProto streaming            - callback queries & inline buttons
                        |                                     |
                        |                           +---------+---------+
                        |                           |   TelegramGate    |
                        |                           | (2-slot semaphore |
                        |                           |  FloodWait coord) |
                        |                           +---------+---------+
                        |                                     |
        +---------------+-------------------------------------+---------------+
        |                              CORE ENGINE                            |
        |                                                                     |
        |  ENTRYPOINT: bot/__main__.py                                        |
        |       |                                                             |
        |  HANDLERS: bot/workers/handlers/ (pencode, enleech, manage, rebut)  |
        |       |                                                             |
        |  QUEUE: bot/utils/queue_utils.py (_bot.queue in memory/db)          |
        |       |                                                             |
        |  WORKER LOOP: bot/startup/after.py (something() -> thing())         |
        |       |                                                             |
        |  DOWNLOADER: bot/workers/downloaders/ (download.py)                 |
        |       +---> Telegram (pyro.download_media)                          |
        |       +---> Direct / Torrent (aria2 / qBittorrent)                  |
        |       |                                                             |
        |  ENCODER: bot/workers/encoders/ (encode.py -> FFmpeg subprocess)    |
        |       |                                                             |
        |  POST-PROCESSING: bot/utils/screenshot_utils.py (10 screenshots)   |
        |       |                                                             |
        |  COORDINATOR: bot/workers/uploaders/coordinator.py                  |
        |       +---> Telegram (upload.py: reply_video / reply_document)      |
        |       +---> TurboViPlay (turbo.py: aiohttp streaming POST)          |
        |       |                                                             |
        |  POST-UPLOAD: gallery.py (send_media_group), Mediainfo stats        |
        |       |                                                             |
        |  CLEANUP: s_remove(out), download.clean_download()                  |
        +---------------------------------------------------------------------+
```

---

# Full Module Inventory

### Root & Startup
- [`bot/__init__.py`](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/__init__.py): Global state initialization, dual-client configuration (`tele` as Telethon, `pyro` as Pyrogram), logging setup, lock definitions.
- [`bot/__main__.py`](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/__main__.py): Application entrypoint. Starts clients, registers command handlers and callback listeners, initiates startup loop.
- [`bot/config.py`](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/config.py): Static configuration parsing via `python-decouple` and runtime dynamic configuration singleton `_bot`.
- [`bot/startup/before.py`](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/startup/before.py): Pre-startup environment initialization, directory creation, MongoDB connection, timer instantiation (`EnTimer`).
- [`bot/startup/after.py`](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/startup/after.py): Post-connect lifecycle hook, scheduler initialization, startup broadcast, background `something()` queue loop launcher.

### Core Utilities
- [`bot/utils/tg_gate.py`](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/utils/tg_gate.py): Rate-limiting coordinator, bounded concurrency semaphore (`max_concurrent=2`), shared FloodWait cooldown tracker, TTL user/me caching.
- [`bot/utils/bot_utils.py`](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/utils/bot_utils.py): Core utility helpers, state registries (`code`/`decode`), text formatting, time formatters, byte converters, aria2 client factory.
- [`bot/utils/queue_utils.py`](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/utils/queue_utils.py): Queue status message generation, user entity batch resolution, pagination handling.
- [`bot/utils/msg_utils.py`](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/utils/msg_utils.py): Telegram message wrappers (`avoid_flood`, `reply_message`, `edit_message`, `bc_msg`, `report_encode_status`).
- [`bot/utils/os_utils.py`](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/utils/os_utils.py): Filesystem operations, mediainfo inspection, video thumbnail generation, aspect-ratio safe resizing.
- [`bot/utils/screenshot_utils.py`](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/utils/screenshot_utils.py): 10-screenshot generation via FFmpeg, timestamp spacing, memory cleanup.
- [`bot/utils/ani_utils.py`](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/utils/ani_utils.py): AniList GraphQL queries, title and season parsing, metadata tag generation.
- [`bot/utils/rss_utils.py`](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/utils/rss_utils.py): RSS feed polling, feedparser integration, automated command injection.
- [`bot/utils/db_utils.py`](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/utils/db_utils.py): MongoDB asynchronous state synchronization for queues, configs, and filters.
- [`bot/utils/local_db_utils.py`](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/utils/local_db_utils.py): Atomic pickle dump and recovery for disk-based offline persistence.
- [`bot/utils/log_utils.py`](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/utils/log_utils.py): Logging formatting and channel exception forwarder.
- [`bot/utils/FastTelethon.py`](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/utils/FastTelethon.py): Parallel MTProto file transfer utility (unreferenced in active pipeline).

### Handlers & Workers
- [`bot/workers/auto/transcode.py`](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/workers/auto/transcode.py): Master queue transcode pipeline (`thing()`), state transitions, validation, and error recovery.
- [`bot/workers/auto/status.py`](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/workers/auto/status.py): Periodic status message updater for log channel (`autostat()`).
- [`bot/workers/auto/schedule.py`](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/workers/auto/schedule.py): APScheduler interval job runner.
- [`bot/workers/downloaders/download.py`](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/workers/downloaders/download.py): Telegram media and Aria2/qBittorrent download engine.
- [`bot/workers/downloaders/dl_helpers.py`](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/workers/downloaders/dl_helpers.py): Secondary download helper functions, torrent management, cache pre-downloading.
- [`bot/workers/encoders/encode.py`](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/workers/encoders/encode.py): Subprocess lifecycle manager for FFmpeg encoding, bounded stderr stream reader, process group killer.
- [`bot/workers/uploaders/coordinator.py`](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/workers/uploaders/coordinator.py): Multi-destination upload manager (Telegram + TurboViPlay).
- [`bot/workers/uploaders/upload.py`](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/workers/uploaders/upload.py): Telegram Pyrogram document/video uploader with throttled progress updates.
- [`bot/workers/uploaders/turbo.py`](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/workers/uploaders/turbo.py): TurboViPlay direct web API streaming uploader.
- [`bot/workers/uploaders/dump.py`](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/workers/uploaders/dump.py): Raw file dumping handler for leech commands.
- [`bot/workers/uploaders/gallery.py`](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/workers/uploaders/gallery.py): 10-screenshot album uploader using Pyrogram `send_media_group`.
- [`bot/workers/handlers/queue.py`](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/workers/handlers/queue.py): Queue intake command handlers (`pencode`, `/add`, `/clear`, `/queue`).
- [`bot/workers/handlers/manage.py`](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/workers/handlers/manage.py): Administrative bot controls (`/restart`, `/clean`, `/pause`, filter configuration).
- [`bot/workers/handlers/rebut.py`](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/workers/handlers/rebut.py): Direct manual tasks (`/download`, `/upload`, `/mediainfo`, `/mux`).
- [`bot/workers/handlers/stuff.py`](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/workers/handlers/stuff.py): Informational and utility handlers (`/start`, `/help`, `/ping`).
- [`bot/workers/handlers/e_callbacks.py`](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/workers/handlers/e_callbacks.py): Inline callback queries for cancel, stats, and info.

---

# Critical Execution Paths

### 1. The Standard Transcode Pipeline
1. **User Media Intake**: Video received via Pyrogram `@pyro.on_message` triggering `pencode()` ([bot/workers/handlers/queue.py](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/workers/handlers/queue.py#L756)).
2. **Enqueue**: Job validated and recorded in `_bot.queue[(chat_id, msg_id)]`. Local state saved via `save2db()`.
3. **Queue Dispatcher**: Background worker `something()` in [bot/startup/after.py](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/startup/after.py#L79) invokes `thing()` in [bot/workers/auto/transcode.py](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/workers/auto/transcode.py#L177).
4. **Status Notice**: `tg_gate.send_status_message` posts `Download Pending…` to user chat via Pyrogram.
5. **Download**: `Downloader.start()` in [bot/workers/downloaders/download.py](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/workers/downloaders/download.py#L152) calls `pyro.download_media()`. Chunks streamed sequentially over MTProto media session.
6. **Input Validation**: `validate_input_file(dl)` ensures input container is non-empty and readable by FFmpeg.
7. **Encoding**: `Encoder.start()` runs FFmpeg via `asyncio.create_subprocess_shell` in a new process group. `_read_stderr_stream()` reads stderr in 8KB chunks.
8. **Output Validation**: `validate_output_file(out, dl, input_duration)` verifies duration match, stream presence, and non-zero size.
9. **Optional Muxing**: If `mux.txt` exists, FFmpeg mux step executes and re-validates final output.
10. **Screenshot Generation**: `generate_screenshots(out)` captures 10 frames at spaced intervals into a temporary folder.
11. **Upload Coordinator**: `upload_to_all()` streams the output file to configured destinations (Telegram via `reply_video`/`reply_document` and TurboViPlay via HTTP POST).
12. **Post-Upload Media Group**: `upload_screenshot_gallery()` sends the 10 screenshots as an album via `pyro.send_media_group`.
13. **Metadata & Stats**: `up.reply()` sends Mediainfo link and compression stats.
14. **Cleanup**: Intermediate and final video files unlinked (`s_remove(out)`), job popped from queue, database saved.

---

# Async / Concurrency Audit

### Concurrency Characteristics
- **Main Processing**: Strictly sequential (1 transcode job at a time per bot instance managed by `something()` loop).
- **Background Schedulers**:
  - `something()`: Continuously loops with 2s–30s sleep.
  - `autostat()`: Loops every 60s to edit status message in `conf.FCHANNEL`.
  - `rss_monitor()`: Runs via APScheduler every `conf.RSS_DELAY` (default 60s).
- **Transient Concurrent Tasks**:
  - `dumpdl`: Launched via `asyncio.create_task` during leech downloads. Concurrently uploads raw file while encoding proceeds.
  - `cache_dl`: Launched via `asyncio.create_task` in `dl_helpers.py` to pre-download next queue item.
  - `forward_task`: Launched via `asyncio.create_task` to forward uploaded media to backup channels.

### Concurrency Vulnerabilities
1. **Missing `queue_lock` in `pencode`**:
   `queue.py` modifies `_bot.queue` without acquiring `queue_lock`, allowing concurrent user uploads to produce race conditions and duplicate entries.
2. **Ungated Torrent Progress Loops**:
   `progress_for_aria2` and `progress_for_qbit` in `download.py` execute concurrent edits without gate control or shared cooldown awareness.
3. **Double Disk Allocation During Leech Dumps**:
   `dumpdl` copies multi-gigabyte media to `dump/` while encoding output is stored in `encode/`, doubling storage footprint.

---

# Telegram API Audit

### Telegram API Interaction Inventory Table

| Operation | Client | Call Site | Frequency | Concurrency | Gated? | Retry? | FloodWait Risk | Notes |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| `download_media` | Pyrogram | `download.py:176` | Per-job | 1 | No | Internal | Low | Native MTProto media streaming. Handled by internal sleep_threshold. |
| `reply_video` | Pyrogram | `upload.py:105` | Per-job | 1 | No | **NO (BUG-02)** | Low | Media-plane upload. Missing FloodWait catch in `upload_video`. |
| `reply_document` | Pyrogram | `upload.py:51` | Per-job | 1 | No | Yes (3x) | Low | Media-plane upload fallback. Properly catches FloodWait and retries. |
| `send_media_group`| Pyrogram | `gallery.py:60` | Per-job | 1 | **Yes** | Yes (3x) | Medium | Holds `tg_gate` semaphore for 3-10s during 10-photo upload (HOL risk). |
| `edit_message_text`| Pyrogram | `upload.py:195` | Every 8s | 1 | **Yes** | Yes (1x) | Medium | Upload progress callback. Correctly gated. |
| `edit_text` | Pyrogram | `download.py:433` | Every 8s | 1 | **Yes** | Yes (1x) | Medium | Telegram download progress callback. Correctly gated. |
| `edit_text` | Pyrogram | `download.py:550` | Every 10s | 1 | **NO (BUG-04)**| Recursive | High | Aria2 progress callback. Ungated and recursive FloodWait. |
| `edit_text` | Pyrogram | `download.py:653` | Every 10s | 1 | **NO (BUG-04)**| Recursive | High | qBittorrent progress callback. Ungated and recursive FloodWait. |
| `edit_text` | Pyrogram | `dl_helpers.py:280`| Per-chunk | Unbounded | **NO (BUG-01)**| No | Dormant | Modulo bug in dead/uncalled code path (`download2`). |
| `client.action` | Telethon | `encode.py:353` | Every 4s | 1 | **NO (BUG-03)**| No | **HIGH** | Runs continuously during multi-hour FFmpeg encode (~900 calls/hr). |
| `get_me` | Telethon | `bot_utils.py:488`| Per-job (2x)| 1 | **NO (BUG-05)**| No | Medium | Called twice in `post_to_tgph` bypassing `tg_gate.get_cached_me`. |
| `get_users` | Pyrogram | `queue_utils.py:84`| On `/queue` | N | **NO (M-01)** | No | Medium | Bypasses `tg_gate.get_cached_user`. |
| `get_users` | Pyrogram | `e_callbacks.py:247`| On cancel | 1 | **NO** | No | Low | Direct lookup on cancel callback. |
| `send_message` | Pyrogram | `msg_utils.py:258` | On broadcast | N | **NO (BUG-06)**| No | High | Unthrottled loop across all users. |
| `edit_message_text`| Pyrogram | `status.py:90` | Every 60s | 1 | **Yes** | Yes (3x) | Low | Controlled status channel updater. |
| `delete_messages` | Pyrogram | `queue_utils.py:44`| On queue | 1 | **NO** | No | Low | Direct cleanup call. |

---

# FloodWait / Rate-Limit Audit

### Distinguishing Rate-Limiting Dimensions
1. **Actual Telegram Server Rate Limiting**:
   Telegram MTProto servers impose hard request quotas per bot token and per IP:
   - Control plane: ~20–30 edits/minute per chat, ~30 requests/second globally across the bot token.
   - Media plane: Monitored independently per data center connection, paced via 1s–2s `FLOOD_WAIT` on chunk requests.
2. **Pyrogram's Internal Flood-Wait Handling**:
   When `upload.GetFile` receives `FLOOD_WAIT_1`, Pyrogram logs:
   `[pyro] Waiting for 1 seconds before continuing (required by "upload.GetFile")`
   and sleeps internally. This is **normal chunk pacing** and does not constitute an application error.
3. **Application-Generated API Bursts**:
   The true drivers of severe FloodWaits (20s–300s+) in this codebase are **control-plane request clumping**:
   - Multiple uncached `get_users` requests during queue rendering.
   - Continuous chat actions during multi-hour encoding tasks (`encode.py:353`).
   - Unthrottled broadcast messages (`msg_utils.py:258-278`).
   - Un-gated torrent progress loops with recursive FloodWait retries (`download.py:550, 653`).
   - Alternating Pyrogram and Telethon edits on identical message IDs.

---

# Media Download Audit

### Media Download Flow Analysis
- Downloads are executed via `pyro.download_media()` in [bot/workers/downloaders/download.py](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/workers/downloaders/download.py#L176).
- Telegram files are addressed via MTProto `InputFileLocation`.
- Chunk Size: Pyrogram uses 1,048,576 bytes (1MB) per `upload.GetFile` chunk.

### Estimated Media Request Volume by File Size
- **1 GB File**: ~1,024 MTProto `upload.GetFile` RPCs.
- **2 GB File**: ~2,048 MTProto `upload.GetFile` RPCs.
- **4 GB File**: ~4,096 MTProto `upload.GetFile` RPCs (Premium user transfer).

### Request Patterns & Bottlenecks
- At 20 MB/s download speed, Pyrogram requests 20 chunks per second.
- Telegram DC servers pace chunk requests by returning `FLOOD_WAIT_1` or `FLOOD_WAIT_2` when buffer fill rates exceed limits.
- **Conclusion**: Media downloads MUST remain outside the `tg_gate` semaphore. Wrapping media downloads in a concurrency semaphore would stall chunk streaming. The existing design properly leaves `download_media` ungated, but application control traffic must be prevented from leaking into the session.

---

# Media Upload Audit

### Upload Implementation Analysis
- Evaluated in [bot/workers/uploaders/upload.py](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/workers/uploaders/upload.py) and [bot/workers/uploaders/coordinator.py](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/workers/uploaders/coordinator.py).
- Video upload: `message.reply_video(supports_streaming=True)`.
- Document upload: `message.reply_document()`.
- Upload chunks: Pyrogram uses 512KB `SaveBigFilePartRequest` parts for files > 10MB.
- A 2 GB video requires ~4,096 part upload RPCs.

### Verification of Failure and Completion
- `UploadCoordinator` accurately verifies `overall_success` and records distinct statuses for Telegram and TurboViPlay.
- Cancellation via inline button sets `is_cancelled = True`, invoking `app.stop_transmission()`.
- File cleanup is strictly deferred until all enabled destinations complete.

---

# Progress Callback Audit

### Audit of Progress Handlers
1. **`Downloader.progress_for_pyrogram`** ([bot/workers/downloaders/download.py](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/workers/downloaders/download.py#L363)):
   - Throttling: `now - self._last_progress_edit >= 8.0 or current == total`.
   - Gate usage: Calls `tg_gate.execute(..., max_wait=1.0, raise_on_flood=False, max_retries=1)`.
   - Flaw: Calls `await parse_dl(self.file_name)` on every edit cycle and performs synchronous `open()` and `json.load()` on `downloads/status.json`.
2. **`Uploader.progress_for_pyrogram`** ([bot/workers/uploaders/upload.py](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/workers/uploaders/upload.py#L137)):
   - Throttling: `now - self._last_progress_edit >= 8.0 or current == total`.
   - Gate usage: Appropriately drops edit if `tg_gate.is_flooded()`.
   - Guard: Boolean `_progress_editing` prevents reentrancy.
3. **`Downloader.progress_for_aria2` & `progress_for_qbit`** ([bot/workers/downloaders/download.py](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/workers/downloaders/download.py#L550-L569), [L653-L672](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/workers/downloaders/download.py#L653-L672)):
   - Ungated: `message.edit_text` called directly.
   - Flaw: Recursive retry on FloodWait without notifying `tg_gate`.
4. **`dl_helpers.progress_for_pyrogram`** ([bot/workers/downloaders/dl_helpers.py](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/workers/downloaders/dl_helpers.py#L244)):
   - Algorithmic Flaw: `if round(diff % 10.00) == 0 or current == total:`.
   - Dormant: Only referenced in `download2()` which is never invoked with `message != None`.

---

# Retry / Recovery Audit

### Retry Behavior Analysis
- `tg_gate.execute()` uses bounded retries (`max_retries=3`).
- On encountering `FloodWait`, records wait duration to `_flood_wait_until`.
- Subsequent callers observe `rem = get_flood_wait_remaining()` and wait before dispatching MTProto requests.
- **Flaws Identified**:
  - Direct calls (`bc_msg`, `report_encode_status`, `progress_for_aria2`, `progress_for_qbit`, `upload_video`) do not consult `_flood_wait_until`, initiating requests while Telegram is actively rate-limiting the account.
  - `progress_for_aria2` and `progress_for_qbit` execute unbounded recursive calls on FloodWait.

---

# TelegramGate Audit

### Inspection of `bot/utils/tg_gate.py`
1. **Semaphore Sizing**: `max_concurrent=2` is appropriate for control-plane requests on bot tokens.
2. **FloodWait Tracking**: Global timestamp `_flood_wait_until` with `asyncio.Lock` coordination is effective.
3. **Head-of-Line Blocking**:
   In [bot/workers/uploaders/gallery.py](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/workers/uploaders/gallery.py#L59), `pyro.send_media_group` is executed inside `tg_gate.execute`. Uploading 10 photos consumes 1 of the 2 gate slots for several seconds, blocking control-plane edits.
4. **Entity Caching**:
   `_user_cache` and `_me_cache` store results with TTL (300s/600s). However, concurrent cache misses for the same ID are not deduplicated.

---

# Connection / Transport Audit

### Multi-Client Session Architecture
- The bot initializes two separate MTProto client libraries:
  - **Telethon**: Session name `"tele"`, stored in `tele.session`.
  - **Pyrogram**: Session name `"pyro"`, stored in memory or local SQLite session.
- **Risks Identified**:
  - Both clients connect using the identical `BOT_TOKEN` and `APP_ID`.
  - Telegram registers two distinct active sessions for the bot.
  - Alternating edits on the same message across clients causes out-of-order state updates and unnecessary DC connection overhead.

---

# Queue / Worker Audit

### Queue Lifecycle
- Jobs reside in `_bot.queue` keyed by `(chat_id, msg_id)`.
- State transitions:
  `Queued -> Pending Download -> Downloading -> Encoding -> Muxing -> Uploading -> Completed -> Cleanup`.
- Single consumer model in `something()` prevents concurrent encoding collisions.
- **Flaws**:
  - Queue mutations in `pencode()` lack synchronization via `queue_lock`.
  - `_bot.queue` keys are tuples `(chat_id, msg_id)`, but some recovery routines expect string representations.

---

# FFmpeg / Subprocess Audit

### Process Execution Safety
- Executed in [bot/workers/encoders/encode.py](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/workers/encoders/encode.py#L172):
  `asyncio.create_subprocess_shell(cmd, stdout=DEVNULL, stderr=PIPE, start_new_session=True)`
- Process Group Management: `start_new_session=True` allows clean group termination via `os.killpg(pgid, signal.SIGTERM)`.
- Stderr Safety: `_read_stderr_stream()` caps buffered stderr to 64KB, eliminating memory leaks on 24-hour encoding jobs.
- **Security Vulnerability**: Command strings are constructed via `cmd = ffmpeg.format(dl, out)` without `shlex.quote()`, presenting command injection risk if filenames contain shell metacharacters.

---

# Storage / File Lifecycle Audit

### File Lifecycle Tracking
- Working directories: `downloads/`, `encode/`, `mux/`, `dump/`, `temp/`.
- Temporary screenshot folders: `temp_screenshots_{title}_{timestamp}/` created and destroyed in `finally` blocks.
- **Premature Cleanup Risk**: The `/clean` command invokes `qclean()` ([bot/utils/os_utils.py](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/utils/os_utils.py#L133)), which executes `shutil.rmtree()` on `downloads/` and `encode/`, destroying active files of running transcoding jobs.

---

# External Services Audit

1. **AniList**:
   - Queries `https://graphql.anilist.co` with a 15-second timeout.
   - Cleanly handles non-200 responses without crashing.
   - Lacks caching: queries are repeated for identical titles across batch episodes.
2. **TurboViPlay**:
   - Robust direct streaming upload via `aiohttp`.
   - Multi-shape payload parsing handles diverse API responses.
   - Timeouts configured (30s connect, 3600s stream).
3. **Aria2 / qBittorrent**:
   - Wrapped via `sync_to_async`. Disabled cleanly on Railway environments.

---

# Persistence Audit

### Persistence Mechanisms
- Primary: MongoDB via `pymongo` (collections `queue`, `code`, `filter`, `rss`, `users`).
- Local Fallback: Atomic pickle dumps (`.local_queue.pkl`, `.local_bqueue.pkl`, etc.) using temporary files and `os.replace`.
- **Integrity**: Queue dictionaries store serializable primitives (`sender_id`, `name`, flags); `Message` objects are properly omitted to allow clean serialization.

---

# Security Audit

1. **Insecure Deserialization (Pickle)**:
   In [bot/startup/before.py](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/startup/before.py#L104), `pickle.loads(raw)` is invoked on raw data retrieved from MongoDB. If the database is compromised, arbitrary code execution is possible.
2. **Shell Injection via FFmpeg Shell**:
   In [bot/workers/encoders/encode.py](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/workers/encoders/encode.py#L172) and `transcode.py:481`, `asyncio.create_subprocess_shell` formats unescaped filename strings into a shell command without `shlex.quote`.
3. **SSRF in Startup Wget**:
   In [bot/startup/before.py](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/startup/before.py#L30), `subprocess.run(["wget", conf.THUMB, "-O", "thumb.jpg"])` executes without validating whether `conf.THUMB` targets loopback or internal cloud metadata addresses.

---

# Error Handling Audit

- Most try/except blocks in handlers cleanly log tracebacks via `await logger(Exception)`.
- **Dangerous Exception Swallowing**:
  - In [bot/workers/downloaders/dl_helpers.py](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/workers/downloaders/dl_helpers.py#L283), `except BaseException: pass` catches and silences `asyncio.CancelledError` and `KeyboardInterrupt`.
  - In [bot/workers/uploaders/upload.py](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/workers/uploaders/upload.py#L131), `except Exception as exc:` in `upload_video` swallows `FloodWait` and reports it as an unknown upload failure.

---

# Logging / Observability Audit

- System logging uses `RotatingFileHandler` writing to `Logs.txt` (20MB limit, 3 backups).
- Telethon and Pyrogram internal verbose connection logs are silenced in production (`conf.DEV == 0`).
- **Telemetry Gap**: No lightweight telemetry tracks active media-plane throughput (MB/s) versus control-plane edit frequency, making it difficult to detect rate pressure before FloodWaits occur.

---

# Performance Audit

### Identified Bottlenecks
1. **Synchronous File I/O in Progress Callbacks**:
   `download.py` performs synchronous `json.load()` and `parse_dl()` every 8 seconds on the async event loop.
2. **Media Group Gate Contention**:
   Uploading 10 screenshot images inside `tg_gate.execute` locks a gate semaphore slot for 3–8 seconds.
3. **Continuous Action Polling**:
   Telethon `client.action()` generates 900 RPCs/hour during encoding with zero user utility.
4. **Duplicate `tele.get_me()` Calls**:
   `bot_utils.py:488-490` executes two back-to-back MTProto queries on every transcode completion.

---

# Test Coverage Audit

- **Current Suite**: 127 automated unit/regression tests in `tests/`.
- **Coverage Strengths**:
  - `TelegramGate` concurrency and FloodWait backoff.
  - Video thumbnail aspect-ratio preserving dimensions.
  - TurboViPlay multi-format response extraction.
  - UploadCoordinator destination isolation.
- **Coverage Blindspots**:
  - No regression test for `dl_helpers.py` modulo burst bug.
  - No test asserting that `upload_video` retries on `FloodWait`.
  - No test verifying that `queue_utils.py` uses the cached user entity.
  - No test verifying Aria2 / qBittorrent progress FloodWait coordination.

---

# Confirmed Bugs

### BUG-01: Severe Modulo-10 API Burst in Download Helper
- **Severity**: LOW
- **Confidence**: HIGH
- **Evidence**: [bot/workers/downloaders/dl_helpers.py](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/workers/downloaders/dl_helpers.py#L247) (`if round(diff % 10.00) == 0 or current == total:`)
- **File**: `bot/workers/downloaders/dl_helpers.py`
- **Function**: `progress_for_pyrogram`
- **Line/range**: Lines 244–285
- **Why it matters**: `round(diff % 10.00) == 0` evaluates to `True` for an entire 1-second floating-point window every 10 seconds. In this window, every chunk invokes `message.edit_text`, causing 20-50 edits/sec. However, call graph tracing reveals this function is only passed inside `download2()` which is never called with `message != None`. It is dormant legacy code, not a live production rate-limit cause.
- **Reproduction path**: Call `dl_helpers.download2(dl, file_id, message=msg, e=rep)` and observe `message.edit_text` firing on every chunk during t=10s.
- **Recommended fix**: Replace with monotonic timestamp comparison: `now - self._last_edit >= 8.0`, wrap in `tg_gate.execute`, and add reentrancy protection.
- **Risk of fixing it**: Extremely low.
- **Expected performance impact**: Prevents severe bursts if this function is ever re-connected.

---

### BUG-02: Video Upload FloodWait Blindness
- **Severity**: HIGH
- **Confidence**: HIGH
- **Evidence**: [bot/workers/uploaders/upload.py](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/workers/uploaders/upload.py#L126-L135)
- **File**: `bot/workers/uploaders/upload.py`
- **Function**: `upload_video`
- **Line/range**: Lines 96–136
- **Why it matters**: `upload_video()` only catches `BadRequest` and `Exception`. When `message.reply_video()` hits `FloodWait`, it is caught by `except Exception`, logs an error, and aborts the upload permanently without retrying or notifying `tg_gate`.
- **Reproduction path**: Mock `message.reply_video` to raise `pyro_errors.FloodWait(value=10)`. The upload fails immediately and returns `None`.
- **Recommended fix**: Add explicit `except pyro_errors.FloodWait as e:` block that records cooldown to `tg_gate.record_flood_wait(e.value)` and retries.
- **Risk of fixing it**: Low.
- **Expected performance impact**: Resilient video uploads without false failures under transient rate limits.

---

### BUG-03: Continuous Chat Action Polling During Encoding
- **Severity**: MEDIUM
- **Confidence**: HIGH
- **Evidence**: [bot/workers/encoders/encode.py](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/workers/encoders/encode.py#L353)
- **File**: `bot/workers/encoders/encode.py`
- **Function**: `await_completion`
- **Line/range**: Lines 350–360
- **Why it matters**: Telethon's `client.action()` context manager sends an MTProto chat action request every 4–5 seconds in a background loop as long as the context remains open. For a 2-hour encode, this sends ~1,800 unnecessary requests.
- **Reproduction path**: Run an encode and inspect outgoing Telethon MTProto requests. An action packet is dispatched every 4 seconds indefinitely.
- **Recommended fix**: Remove `client.action` around long process waits, or send a single one-off action.
- **Risk of fixing it**: Zero.
- **Expected performance impact**: Saves hundreds to thousands of redundant control-plane RPCs per job.

---

### BUG-04: Ungated Progress Edits & Recursive FloodWait in Torrent Downloaders
- **Severity**: HIGH
- **Confidence**: HIGH
- **Evidence**: [bot/workers/downloaders/download.py](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/workers/downloaders/download.py#L550-L569) and [L653-L672](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/workers/downloaders/download.py#L653-L672)
- **File**: `bot/workers/downloaders/download.py`
- **Function**: `progress_for_aria2` & `progress_for_qbit`
- **Line/range**: Lines 550–569, 653–672
- **Why it matters**: Both methods invoke `message.edit_text` directly without `tg_gate.execute`. On `pyro_errors.FloodWait`, they sleep locally without notifying `tg_gate._flood_wait_until` and execute an unbounded recursive call (`await self.progress_for_aria2(...)`), risking recursion overflow and uncoordinated rate-limit violations.
- **Reproduction path**: Start a torrent download with Aria2 or qBittorrent and mock `message.edit_text` to raise `FloodWait(2)`. Observe recursive invocation without `tg_gate` awareness.
- **Recommended fix**: Route edits through `tg_gate.execute`, record FloodWait cooldowns, and convert recursive retries to iterative loops.
- **Risk of fixing it**: Low.
- **Expected performance impact**: Eliminates recursion stack leaks and coordinates rate limits across all download engines.

---

### BUG-05: Double Uncached Telethon `get_me` on Transcode Completion
- **Severity**: MEDIUM
- **Confidence**: HIGH
- **Evidence**: [bot/utils/bot_utils.py](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/utils/bot_utils.py#L488-L490)
- **File**: `bot/utils/bot_utils.py`
- **Function**: `post_to_tgph`
- **Line/range**: Lines 488–493
- **Why it matters**: When posting Mediainfo to Telegraph, `post_to_tgph` calls `(await tele.get_me()).first_name` and `(await tele.get_me()).username` consecutively, firing 2 redundant MTProto RPCs on every single encode completion.
- **Reproduction path**: Complete an encode and monitor Telethon outbound RPCs during Telegraph post creation. Two `GetMeRequest` calls fire back-to-back.
- **Recommended fix**: Call `await tg_gate.get_cached_me(tele, client_key="tele")` once and extract `first_name` and `username` from the cached entity.
- **Risk of fixing it**: Zero.
- **Expected performance impact**: Eliminates 2 redundant MTProto roundtrips per completed job.

---

### BUG-06: Unthrottled Broadcast Burst in `bc_msg`
- **Severity**: MEDIUM
- **Confidence**: HIGH
- **Evidence**: [bot/utils/msg_utils.py](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/utils/msg_utils.py#L256-L275)
- **File**: `bot/utils/msg_utils.py`
- **Function**: `bc_msg`
- **Line/range**: Lines 247–285
- **Why it matters**: `bc_msg` loops over all owner and temporary users sending raw `pyro.send_message` in a tight loop with zero delay, zero concurrency limiting, and no `tg_gate` coordination, immediately triggering account FloodWaits if user count is large.
- **Reproduction path**: Populate `_bot.temp_users` with 30 user IDs and invoke `bc_msg("test")`. Observe 30 simultaneous send requests dispatched without delay.
- **Recommended fix**: Route sends through `tg_gate.execute` with pacing delay (`await asyncio.sleep(0.1)` between sends).
- **Risk of fixing it**: Low.
- **Expected performance impact**: Eliminates broadcast-induced FloodWaits.

---

### BUG-07: Missing `queue_lock` Synchronization in `pencode`
- **Severity**: HIGH
- **Confidence**: HIGH
- **Evidence**: [bot/workers/handlers/queue.py](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/workers/handlers/queue.py#L776-L820)
- **File**: `bot/workers/handlers/queue.py`
- **Function**: `pencode`
- **Line/range**: Lines 776–825
- **Why it matters**: `pencode()` checks `if name in item:` and executes `queue.update()` on `_bot.queue` without acquiring `queue_lock`. Concurrent incoming user uploads can interleave, bypassing deduplication and corrupting queue order.
- **Reproduction path**: Simulate two concurrent `pencode` calls with identical file names. Both pass the duplicate check and insert duplicate entries into `_bot.queue`.
- **Recommended fix**: Wrap queue read, check, and update inside `async with queue_lock:`.
- **Risk of fixing it**: Low.
- **Expected performance impact**: Guarantees atomic queue mutations without noticeable latency.

---

### BUG-08: Progress Edit Storm & Semantic False-Success Logging in Encoder
- **Severity**: CRITICAL
- **Confidence**: HIGH
- **Evidence**: [bot/workers/encoders/encode.py](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/workers/encoders/encode.py#L820-L895)
- **File**: `bot/workers/encoders/encode.py`
- **Function**: `Encoder._progress_updater`
- **Why it matters**:
  1. The progress updater dispatched message edits every 4 seconds continuously across multi-hour encodes (~900 edits/hour) without adaptive pacing or priority separation, triggering severe Telegram FloodWaits (e.g. 36,809s / 10.2 hours).
  2. When `tg_gate.execute` suppressed a FloodWait and returned `None`, the surrounding code still logged `[Encoder] TELEGRAM PROGRESS EDIT SUCCESS`, presenting a false picture of health.
  3. On exception, fallback blocks executed raw ungated `await event.edit(...)`, bypassing `tg_gate` entirely.
- **Reproduction path**: Run an FFmpeg encode with stderr progress. Simulate Telegram rate limit where `tg_gate.execute` returns `None`. Observe false `SUCCESS` log and eventual FloodWait crash.
- **Recommended fix**: Implement adaptive progress intervals (8s standard, 15s near completion), route edits with `priority=PRIORITY_LOW, max_wait=0.0, raise_on_flood=False`, log `SUCCESS` only when result is not `None`, and eliminate ungated fallback edits.
- **Risk of fixing it**: None.
- **Expected performance impact**: Reduces Telegram control-plane request volume by >60% and eliminates progress-induced FloodWait freezes.

---

### BUG-09: Ungated `msg.edit()` in `report_encode_status` Crashing Completed Jobs
- **Severity**: CRITICAL
- **Confidence**: HIGH
- **Evidence**: [bot/utils/msg_utils.py](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/utils/msg_utils.py#L370)
- **File**: `bot/utils/msg_utils.py`
- **Function**: `report_encode_status`
- **Why it matters**: In the urgent production incident, an encode reached 99.8% completion (ETA 00:00:03). Immediately upon returncode=0, `report_encode_status` called `await msg.edit(reply)` directly without routing through `tg_gate` and without exception handling. Telegram raised `telethon.errors.rpcerrorlist.FloodWaitError: A wait of 36809 seconds is required`. The uncaught exception crashed the worker and aborted the pipeline, making a perfectly completed transcode appear failed.
- **Reproduction path**: Complete an FFmpeg transcode while Telegram edit operations are subject to a FloodWait. Observe unhandled `FloodWaitError` crash in `report_encode_status`.
- **Recommended fix**: Route all completion and failure edits in `report_encode_status` through `tg_gate.execute(msg.edit, ..., priority=PRIORITY_NORMAL, max_wait=5.0, raise_on_flood=False)` wrapped in try/except blocks.
- **Risk of fixing it**: None.
- **Expected performance impact**: Protects completed encode jobs from being aborted due to Telegram status reporting failures.

---

### BUG-10: Global Queue Processing Freeze on FloodWait in `something()`
- **Severity**: CRITICAL
- **Confidence**: HIGH
- **Evidence**: [bot/startup/after.py](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/startup/after.py#L120-L136)
- **File**: `bot/startup/after.py`
- **Function**: `something`
- **Why it matters**: The background worker loop checked `rem = tg_gate.get_flood_wait_remaining()` and looped `await asyncio.sleep(min(rem, 15.0))` for the entire duration of the wait. When a 36,809s edit FloodWait was recorded globally, `something()` froze all queue processing for 10.2 hours, halting all local jobs, encodes, and downloads even when local resources were idle.
- **Reproduction path**: Set active FloodWait duration to 36,809s and inspect `something()` task. Observe continuous 15s sleep loop for 10 hours without checking `_bot.queue`.
- **Recommended fix**: Scope FloodWait so edit cooldowns never block the queue, bound queue sleep check to `min(rem, 5.0)` only when `rem <= 30.0s`, and wrap loop body in try/except to prevent silent worker death.
- **Risk of fixing it**: None.
- **Expected performance impact**: Completely prevents multi-hour worker freezes.

---

### BUG-11: Subprocess Pipe Deadlock in `enshell()`
- **Severity**: HIGH
- **Confidence**: HIGH
- **Evidence**: [bot/utils/os_utils.py](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/utils/os_utils.py#L25-L53)
- **File**: `bot/utils/os_utils.py`
- **Function**: `enshell`
- **Why it matters**: `enshell()` read `process.stderr` until EOF before attempting to read `process.stdout`. If the executed command (e.g. `ffprobe` on complex media) produced more than 64KB on stdout, the OS pipe buffer filled up, blocking the subprocess on stdout. Meanwhile `enshell()` remained blocked waiting for stderr EOF. Neither progressed, causing a permanent async deadlock.
- **Reproduction path**: Execute `enshell()` on a command generating 128KB on stdout and 128KB on stderr. Observe indefinite hang.
- **Recommended fix**: Read `stdout` and `stderr` concurrently using `asyncio.gather(_read_stdout(), _read_stderr())` and call `await process.wait()`.
- **Risk of fixing it**: None.
- **Expected performance impact**: Eliminates hangs and zombie processes on verbose shell commands.

---

### BUG-12: System-Wide Ungated Telegram Message Edits Bypassing TelegramGate
- **Severity**: HIGH
- **Confidence**: HIGH
- **Evidence**: Multiple files across `bot/` (`msg_utils.py`, `queue.py`, `batch_utils.py`, `upload.py`, `dump.py`, `manage.py`, `rebut.py`, `stuff.py`, `before.py`)
- **File**: Multiple modules
- **Why it matters**: Numerous handlers invoked `await msg.edit(...)` or `await event.edit(...)` directly without `tg_gate`. During periods of rate limiting, these direct calls triggered unhandled `FloodWaitError` or `BadRequest` exceptions and slept for unconstrained durations (e.g. `await asyncio.sleep(e.seconds)`).
- **Reproduction path**: Search codebase for `.edit(`. Observe scattered raw calls across handlers.
- **Recommended fix**: Route all message edits through `edit_message()` or `tg_gate.execute()`, cap flood wait sleeps to `<= 30s`, and eliminate ungated bypasses.
- **Risk of fixing it**: None.
- **Expected performance impact**: Unifies rate limiting under a single coherent architecture and eliminates unhandled FloodWait crashes.

---

---

# High-Risk Issues

### H-01: Insecure Pickle Deserialization from Database
- **Severity**: HIGH
- **Confidence**: HIGH
- **Evidence**: [bot/startup/before.py](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/startup/before.py#L104) (`out = pickle.loads(raw)`)
- **File**: `bot/startup/before.py`
- **Function**: `load_db`
- **Line/range**: Lines 96–122
- **Why it matters**: Storing pickled objects in an external MongoDB allows arbitrary code execution if MongoDB credentials or network connection are intercepted or tampered with.
- **Reproduction path**: Insert a crafted pickle payload into MongoDB `queue` collection under `_id: bot_id`. On bot startup, `load_db` unpickles the payload and executes the payload's `__reduce__` exploit code.
- **Recommended fix**: Migrate database serialization from `pickle` to standard JSON/BSON dictionaries.
- **Risk of fixing it**: Requires database migration strategy for existing active queue records.
- **Expected performance impact**: Negligible.

---

### H-02: Indiscriminate Storage Deletion via `/clean`
- **Severity**: HIGH
- **Confidence**: HIGH
- **Evidence**: [bot/utils/os_utils.py](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/utils/os_utils.py#L133-L140) in `qclean()` called by `manage.py:180`
- **File**: `bot/utils/os_utils.py`
- **Function**: `qclean`
- **Line/range**: Lines 133–140
- **Why it matters**: Invoking `/clean` deletes the entire `downloads/` and `encode/` directory trees indiscriminately, wiping out in-flight downloads and running FFmpeg processes.
- **Reproduction path**: Start a large transcode job, send `/clean` as owner. Notice the active `downloads/` and `encode/` files vanish, causing FFmpeg to exit with error code 1.
- **Recommended fix**: Verify that no jobs are active (`ejob.pending()` or `ejob.running()`) before deleting directories, or clean only orphaned files.
- **Risk of fixing it**: Low.
- **Expected performance impact**: Prevents accidental job destruction.

---

# Medium-Risk Issues

### M-01: Queue Message Bypasses User Cache
- **Severity**: MEDIUM
- **Confidence**: HIGH
- **Evidence**: [bot/utils/queue_utils.py](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/utils/queue_utils.py#L84)
- **File**: `bot/utils/queue_utils.py`
- **Function**: `get_queue_msg`
- **Line/range**: Lines 80–91
- **Why it matters**: Every `/queue` call invokes `pyro.get_users(list(user_ids))` directly, bypassing `tg_gate.get_cached_user` and creating control-plane request spikes when users inspect queues.
- **Reproduction path**: Enqueue 5 jobs from different users. Send `/queue` twice in 5 seconds. Monitor Pyrogram API requests to see `get_users` called twice instead of leveraging cache.
- **Recommended fix**: Iterate over `user_ids` and query through `await tg_gate.get_cached_user(pyro, uid)`.
- **Risk of fixing it**: Very low.
- **Expected performance impact**: Instant `/queue` rendering and zero redundant `get_users` requests for familiar users.

---

### M-02: Synchronous File I/O Inside Progress Callback
- **Severity**: MEDIUM
- **Confidence**: HIGH
- **Evidence**: [bot/workers/downloaders/download.py](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/workers/downloaders/download.py#L381)
- **File**: `bot/workers/downloaders/download.py`
- **Function**: `progress_for_pyrogram`
- **Line/range**: Lines 379–386
- **Why it matters**: Synchronously opening and parsing `downloads/status.json` on every progress update blocks the async event loop, delaying chunk reads.
- **Reproduction path**: Benchmark loop latency while streaming at 30 MB/s with frequent progress edits. Observe event loop tick delay during disk read.
- **Recommended fix**: Read status asynchronously using `aiofiles` or query an in-memory boolean flag (`_bot.is_running`).
- **Risk of fixing it**: Low.
- **Expected performance impact**: Eliminates event-loop blocking on disk I/O during downloads.

---

# Low-Risk Issues

### L-01: Redundant `anitopy.parse` on Every Progress Update
- **Severity**: LOW
- **Confidence**: HIGH
- **Evidence**: [bot/workers/downloaders/download.py](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/workers/downloaders/download.py#L414)
- **File**: `bot/workers/downloaders/download.py`
- **Function**: `progress_for_pyrogram`
- **Line/range**: Line 414
- **Why it matters**: Calls `await parse_dl(self.file_name)` on every 8-second progress edit, repeatedly executing regex parsing on an immutable filename string.
- **Reproduction path**: Profile CPU time inside `Downloader.progress_for_pyrogram`. Notice `parse_dl` regex evaluations repeat every 8 seconds.
- **Recommended fix**: Cache the parsed string in `self._cached_dl_info` during `start()`.
- **Risk of fixing it**: Zero.
- **Expected performance impact**: Saves CPU cycles in the download progress loop.

---

# False Alarms / Non-Issues

### FA-01: `upload.GetFile` Wait Messages Classified as Fatal Application Bugs
- **Severity**: INFO
- **Confidence**: HIGH
- **Evidence**: Production log entries: `[pyro] Waiting for 1 seconds before continuing (required by "upload.GetFile")`
- **File**: `bot/workers/downloaders/download.py`
- **Function**: `pyro.download_media`
- **Line/range**: Lines 176–185
- **Why it matters**: Users often misclassify these logs as application deadlocks or critical bugs. In reality, this is **normal Pyrogram MTProto chunk pacing** returned by Telegram servers when chunk download rates exceed burst limits. Pyrogram automatically sleeps for 1-2s and resumes without failing.
- **Reproduction path**: Download any 2GB video at > 20 MB/s; Telegram DC servers return `FLOOD_WAIT_1` or `FLOOD_WAIT_2` on chunk boundaries.
- **Recommended fix**: Do NOT wrap media downloads in `TelegramGate` or add artificial delays. Let Pyrogram handle chunk pacing natively.
- **Risk of fixing it**: N/A.
- **Expected performance impact**: Prevents catastrophic slowdowns that would occur if media chunks were serialized through control-plane gates.

---

### FA-02: TelegramGate Semaphore Believed to Throttle Media Transfers
- **Severity**: INFO
- **Confidence**: HIGH
- **Evidence**: [bot/utils/tg_gate.py](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/utils/tg_gate.py#L137) (`async with self._semaphore:`)
- **File**: `bot/utils/tg_gate.py`
- **Function**: `execute`
- **Line/range**: Lines 137–155
- **Why it matters**: Hypothesizing that `TelegramGate` throttles video download or upload transfer speeds is false. `pyro.download_media()` and `message.reply_video()` are NOT called through `tg_gate.execute()`. They transfer binary streams directly over independent MTProto data connections.
- **Reproduction path**: Inspect call sites of `tg_gate.execute()`. None wrap media binary transfers.
- **Recommended fix**: Keep binary media transfers separate from control-plane gating.
- **Risk of fixing it**: N/A.
- **Expected performance impact**: Ensures media transfers achieve line-rate throughput while control operations stay safely bounded.

---

# Recommended Architecture

```
                    +--------------------------------+
                    |        BOT ARCHITECTURE        |
                    +--------------------------------+
                                    |
                  +-----------------+-----------------+
                  |                                   |
         [CONTROL PLANE]                       [MEDIA PLANE]
    - Bounded TelegramGate               - Native Pyrogram Streaming
      (Semaphore = 2)                    - NO Gate Semaphore on Chunks
    - Entity Cache (TTL 300s)            - Download: pyro.download_media
    - Progress Throttling (8s min)       - Upload: reply_video / reply_doc
    - Reentrancy Guards                  - Separate DC Media Sessions
    - Global FloodWait Cooldown          - Failures handled natively
    - Single Client for Edits            - Full unconstrained bandwidth
```

1. **Strict Plane Separation**: Keep media-plane chunk streaming independent of control-plane gates.
2. **Unified Message Owner**: Direct all progress edits through Pyrogram rather than alternating with Telethon.
3. **Control-Plane Rate Budget**: Limit all progress edits to a minimum of 8.0s intervals with in-memory reentrancy locks.

---

# FloodWait Reduction Strategy

1. **Eliminate All Gate Bypasses**: Route all message edits, user queries, and notifications through `tg_gate`.
2. **Harden Video Uploads**: Catch `pyro_errors.FloodWait` in `upload_video()`, update `tg_gate`, and retry.
3. **Kill Encoding Chat Actions**: Discontinue `client.action()` background tasks during long transcoding runs.
4. **Cache Entity Queries**: Route all `get_users` and `get_me` calls through `TelegramGate` TTL caches.
5. **Honor Global Cooldown**: Ensure any component encountering `FloodWait` updates `tg_gate._flood_wait_until` so all tasks pause cooperatively.

---

# Performance Optimization Opportunities

1. **Pre-Parsed Filename Metadata**: Compute `parse_dl()` once upon download start and reuse across all progress updates.
2. **Async Status Flag**: Replace disk-based `downloads/status.json` polling with an in-memory `_bot.running` boolean.
3. **Ungated Album Uploads**: Move `send_media_group` outside the 2-slot semaphore to prevent holding up progress edits.
4. **AniList Response Cache**: Cache anime query results by title to prevent repeated HTTP requests during batch processing.

---

# Prioritized Action Plan

1. **Phase 1: Critical Rate-Limiting & Upload Resiliency Fixes**
   - Add `FloodWait` handling and retry to `upload.py:upload_video`.
   - Fix ungated edits and recursive FloodWait in `download.py:progress_for_aria2` and `progress_for_qbit`.
   - Remove continuous `client.action()` in `encode.py:await_completion`.
2. **Phase 2: TelegramGate Enforcement & Caching**
   - Route `queue_utils.py` user queries through `tg_gate.get_cached_user`.
   - Cache `tele.get_me()` in `bot_utils.py:post_to_tgph` via `tg_gate.get_cached_me`.
   - Protect `_bot.queue` modifications in `queue.py` with `queue_lock`.
3. **Phase 3: Progress & Performance Optimizations**
   - Cache `parse_dl()` string in `Downloader`.
   - Replace synchronous file I/O in progress updates.
   - Paced delivery for broadcast messages in `bc_msg`.
4. **Phase 4: Security Hardening**
   - Apply `shlex.quote` to filenames formatted into FFmpeg subprocess commands.
   - Migrate MongoDB persistence from pickle to JSON.

---

# Forensic Investigation: Startup 25,468s Send FloodWait (Incident A) & Pyrogram media=None (Incident B)

## 1. Incident Timeline & Symptom Analysis

In recent production deployments, two severe symptoms were observed:

1. **Incident A (Massive Telegram Send FloodWait)**:
   ```text
   [telegram-gate] FloodWait detected: category=send method=send_message wait=25468s
   [telegram-gate] Skipping status message ... due to active FloodWait
   apscheduler.scheduler - INFO - Paused scheduler job processing
   ```
2. **Incident B (Repeated Pyrogram `media=None` Failure)**:
   ```text
   bot/workers/downloaders/download.py line 213
   AttributeError: 'NoneType' object has no attribute 'file_id'
   inside: await pyro.download_media(...)
   ```

## 2. Root Cause Analysis: Causal Chain Connecting Incident A & B

Forensic inspection revealed that **Incident A and Incident B are inextricably linked through a continuous un-evicted job loop**:

```text
Job queued with (sender_id, None) in u_msg (pickle safety)
                      │
                      ▼
transcode.py attempts pyro.get_messages(chat_id, msg_id)
      (Message deleted, rate-limited, or unavailable)
                      │
                      ▼
message remains None ──► msg_p = tg_gate.send_status_message(...)
                      │
                      ▼
transcode.py line 245 overwrote: message = msg_p if (not message)
      (If msg_p was None or text message, message had no media)
                      │
                      ▼
download.start(name, None, message, msg_p) called
                      │
                      ▼
download.py line 211 branched to else: await pyro.download_media(message=file)
      (file was None -> None.file_id raised raw AttributeError)
                      │
                      ▼
transcode.py caught AttributeError in outer except Exception:
                      │
                      ▼
skip(queue_id) invoked without completing ejob passes:
      ejob.pending() returned True -> skip() returned early WITHOUT popping queue!
                      │
                      ▼
Queue retained broken job; transcode.py called logger(Exception)
      -> logger() fired tele.send_message to LOG_CHANNEL
                      │
                      ▼
something() worker loop picked up the EXACT SAME JOB 5 seconds later
                      │
                      ▼
Infinite loop created hundreds of send_message RPCs to Telegram within minutes
                      │
                      ▼
Telegram servers imposed a 25,468s (~7 hour) FloodWait on sendMessage
                      │
                      ▼
tg_gate.record_flood_wait lacked category scoping for 'send':
      fell through to else: setting self._flood_wait_until (GLOBAL gate blocked!)
```

## 3. APScheduler Investigation: `Paused scheduler job processing`

The log message `apscheduler.scheduler - INFO - Paused scheduler job processing` was investigated.
- **Root Cause**: In `bot/utils/rss_utils.py:24-26`, `rss_monitor()` checks:
  ```python
  if len(_bot.rss_dict) == 0:
      scheduler.pause()
      return
  ```
- **Finding**: APScheduler pauses purely because there are 0 active RSS feeds in `_bot.rss_dict` at startup. It is **completely independent** of Telegram FloodWait and is normal expected behavior when RSS feeds are not configured.

## 4. Remediation Architecture & Implemented Fixes

1. **Category Scoping in `TelegramGate` (`bot/utils/tg_gate.py`)**:
   - `record_flood_wait` now explicitly partitions cooldowns into scoped buckets: `"send"`, `"edit"`, `"media_group"`, `"delete"`, and `"callback"`.
   - A `send_message` FloodWait (e.g. 25,468s) records to `_method_flood_until["send"]` and does **NOT** poison `_flood_wait_until` (global).
   - Edits, callbacks, downloads, and FFmpeg encodes proceed unhindered even during a send FloodWait.

2. **Pre-Download Validation (`bot/workers/downloaders/download.py`)**:
   - Introduced `validate_pyrogram_media(target) -> Tuple[bool, str, str]` before calling `pyro.download_media()`.
   - Validates that target is a valid Pyrogram `Message` with media, a valid media object with `.file_id`, or a valid `file_id` string.
   - Rejects `None` or text messages with structured error logging (job ID, chat ID, media type, and failure reason).
   - Sets `self.download_error`, unregisters, cleans up, and returns `None` without raising raw `AttributeError`.
   - Converted recursive FloodWait retries to bounded iterative retries adhering to anti-pattern rules.
   - Disallowed sleeps exceeding 30.0s during downloads.

3. **Separation of Source Message from Status Message (`bot/workers/auto/transcode.py`)**:
   - Eliminated `message = msg_p if (einfo.uri or not message) else message`.
   - Validates that source Telegram message exists and contains media before attempting download.
   - Guarded `f_msg.text` in failure reporting to prevent secondary `AttributeError`.

4. **Guaranteed Queue Eviction on Fatal Errors (`bot/workers/auto/transcode.py`)**:
   - Updated `skip(queue_id, force=False)` with `force=True` support.
   - When `force=True`, `ejob.complete()` and `einfo.batch = None` are called, guaranteeing unconditional eviction from `_bot.queue` and `_bot.batch_queue`.
   - All fatal pipeline exits (download fail, invalid input, encode fail, mux fail, upload fail, outer exception) use `skip(queue_id, force=True)`, ending infinite queue crash loops forever.

5. **API Flood Throttling (`bot/utils/log_utils.py` & `bot/startup/after.py`)**:
   - `group_logger` checks `tg_gate.is_flooded(method="send")` and aborts immediately if send cooldown is active.
   - Added a 3-second minimum throttle between Telegram error logs to prevent RPC storms.
   - `onstart()` checks `tg_gate.is_flooded(method="send")` and skips greeting broadcasts when under send FloodWait.
