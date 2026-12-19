# ENC - Telegram Media Encoding Bot

[![pyLint](https://github.com/Nubuki-all/Tg-encoder/actions/workflows/pyLint.yml/badge.svg?branch=main)](https://github.com/Nubuki-all/Tg-encoder/actions/workflows/pyLint.yml)

A Telegram bot for automated video encoding with multi-destination upload support (Telegram and TurboViPlay).

## Features

- FFmpeg-based video encoding with customizable presets, opt-in 3-stage overlapped upload/encode pipeline (`PIPELINE_OVERLAP`, live `/settings` toggle), automatic HW-to-SW startup fallback, proactive container cgroup thread/memory bounds (`AUTO_CGROUP_TUNE`), automatic Out-of-Memory low-memory retry, Auto HDR10/HLG→SDR tonemapping (`HDR_MODE`, `-tonemap`), 3-point consensus black-bar `-autocrop`, 2-pass EBU R128 loudness normalization (`-norm`), and subtitle burn-in (`-hardsub`) with Arabic/Unicode Fedora font stack (`google-noto-sans-arabic-fonts`, `liberation-sans-fonts`)
- Zero-touch automation: declarative `/autorule` router (`chat`/`re`/`size`/`height`/`dur` → preset/target/spoiler/pri/autocrop/tonemap), non-eval `/capfmt` rich caption template engine (27 tokens + conditionals), and `/cleanname` smart spam/codec filename cleaner
- Live Telegram HTML progress cards with **12-hour completion clock** (`Ends ~03:05 PM` / `Tomorrow 01:15 AM` in `DISPLAY_TIMEZONE`, `/window`-aware), `<blockquote expandable>` Before→After `/diff` & technical panels, styled action buttons, and native `copy_text` buttons (`/get`, `/mget`, error traces)
- Safe 60s requester-locked 2-step inline confirmations on destructive commands (`/clean`, `/clear all` with automatic pre-clear JSON backup, `/nuke`, with `-y` / `--force` override)
- Pro Media Studio utilities: highlight sample montage (`/sample` + adaptive post-encode `AUTO_SAMPLE`), multi-point CRF benchmark (`/crftest`), standalone EBU R128 2-pass `/norm`, embedded & external `.srt`/`.ass` `/hardsub`, 3×4s SSIM/PSNR/VMAF + Pillow 2×2 zoomed 1:1 pixel crop `/compare`, range/chapter `/trim` & `/split`, interactive `/tracks` stream picker + declarative `/tracks rule` auto-selector, `/diff` inspector, and persistent `/history` compression ledger
- Multi-destination uploads: Telegram, TurboViPlay, or both (`UPLOAD_TARGETS`)
- Large-queue power controls (600+ items): O(1) `file_unique_id` duplicate detection with Force Enqueue, priority lanes (`-pri high|low`), `/sortq series`, `/qfilter`, `/qbulk`, 1-step `/qundo`, portable UTF-8 JSON `/qexport` & `/qimport [merge|replace]`, `/cancel`/`/skip` Stage 2 control, per-codec EWMA ETA, `/settings` v2 (`⚡ Perf` tab + `export`/`import`), **Quiet Mode** (`/quiet` 60s pinned live dashboard + 25-job milestone & batch digests), scheduled Cairo `/digest`, persistent categorized `/failed` dead-letter queue, `/health` live telemetry card, and `DISK_MIN_FREE_GB` workspace guard + `/disk` cleanup panel
- Tiered structured logging with 100-entry live error ring (`/logs -err`) and filtered file `/logs` (`-t`, `-e`, `-g`, `-s`)
- AniList integration, RSS feed auto-processing, MediaInfo captioning, and custom pattern renaming
- Persistent queue, filter, and encode ledger storage (MongoDB or local SQLite WAL)
- Download support: direct links, Telegram files, torrents (aria2/qBittorrent)
- Forward channel with live status updates
- Stability features: process group isolation, bounded memory, 48-hour watchdog, and active-encode low-disk auto-pause

## Architecture

### Processing Pipeline

```
Input (link/file/RSS)
  ↓
Download & Cache
  ↓
Input Validation (ffprobe)
  ↓
FFmpeg Encoding (process group isolation, bounded stderr)
  ↓
Output Validation (ffprobe)
  ↓
Optional Mux
  ↓
Final Validation
  ↓
Upload (Telegram / TurboViPlay)
  ↓
Safe Retention & Cleanup
```

### Multi-Destination Direct Upload Targets

The bot delivers validated encoded media directly to any combination of destinations configured via `UPLOAD_TARGETS`:

- **`telegram`**: Direct streaming upload via Telegram (Pyrogram).
- **`turbo`**: Direct Web Upload to TurboViPlay (multipart/form-data via dynamically discovered upload server).

#### Example Target Configurations
```bash
# Upload to Telegram only (default)
UPLOAD_TARGETS=telegram

# Upload to Telegram and TurboViPlay
UPLOAD_TARGETS=telegram,turbo

# Upload to TurboViPlay only
UPLOAD_TARGETS=turbo
```

*(Legacy `UPLOAD_MODE=telegram|turbo|both` remains fully supported for backward compatibility).*

#### Direct Streaming Architecture
1. Output file is encoded and validated locally.
2. The `UploadCoordinator` dispatches direct streaming uploads to each selected destination.
3. Uploads stream binary data directly from disk via `aiohttp` multipart payload (no full file loading into RAM).
4. Each destination failure is isolated; one destination failing does not prevent others from finishing.
5. Once all selected destinations finish, the local output file is cleaned up immediately.

---

## Configuration

All configuration is handled via environment variables. For local/VPS deployment, rename `.env.sample` to `.env` and configure your variables.

### Required Variables

| Variable | Description |
|----------|-------------|
| `APP_ID` | Telegram API ID from [my.telegram.org](https://my.telegram.org) |
| `API_HASH` | Telegram API Hash from [my.telegram.org](https://my.telegram.org) |
| `BOT_TOKEN` | Telegram bot token from [@BotFather](https://t.me/botfather) |
| `OWNER` | Space-separated user IDs of bot owners (at least one required) |

### Direct Upload Configuration

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `UPLOAD_TARGETS` | str | `telegram` | Comma-separated list of upload destinations (`telegram`, `turbo`) |
| `TURBO_API_KEY` | str | None | TurboViPlay API key (**required** if `turbo` is in `UPLOAD_TARGETS`) |
| `TURBO_FOLDER_ID` | str | None | TurboViPlay folder ID / name |
| `UPLOAD_AS_VIDEO` | bool | False | Force Telegram upload as video (not document) |
| `UPLOAD_VIDEO_AS_SPOILER` | bool | False | Mark video uploads as spoiler |

### Database / Persistence

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `DATABASE_URL` | str | None | MongoDB connection URL (if not set, uses local file-based persistence) |
| `DBNAME` | str | `ENC` | MongoDB database name |

Without `DATABASE_URL`, `python -m bot` opens `bot_state.sqlite3` in the working directory. Use a persistent, writable local volume with SQLite file locking. On Railway, files on the ephemeral filesystem can disappear during redeploys. With MongoDB configured, queue persistence continues to use MongoDB. The settings, quarantine and job journal files retain their existing formats.

The first local startup imports each legacy store once in a single transaction. Supported inputs include `.local_queue.pkl`, `.local_bqueue.pkl`, `.local_qmeta.pkl`, `.local_rssdb.pkl`, `.t_users.pkl`, `.crf.pkl`, `.encode_history.pkl`, `.thumb_override.pkl` and corresponding `.pickle` files. Originals are left in place. An empty initialized queue stays empty. If migration fails, stop the bot, check free space and permissions, and repair the reported snapshot from a trusted backup before retrying.

#### Recovery

1. Stop the bot. Keep a copy of the database, any matching `-wal` and `-shm` files, original snapshots, configuration files and job journal together. Never discard a live WAL.
2. To export current SQLite data for a legacy installation, use the configured bot environment and run `python -m scripts.export_local_state recovery --database bot_state.sqlite3` from the repository root. The destination must be new. Keep it private. The export includes hidden pickle files and stored FFmpeg text overrides.
3. For rollback, copy the exported files into a clean, stopped legacy installation with its configuration. For a fresh SQLite import, use a clean working directory containing the verified snapshots and no previous database. Copy media and the journal separately if resuming work. Never import snapshots from untrusted sources.

#### Maintenance and backups

Use `/settings maintenance` or the Maintenance button. Profiles retain the first three preferences below. Use `/settings set KEY VALUE` or `/settings reset KEY` to change one preference.

| Key | Default | Effect |
|---|---|---|
| `auto_backup_enabled` | off | Send scheduled gzip JSON backups to the first configured owner by DM |
| `auto_backup_interval_hours` | 24 | Delivery interval from 6 to 168 hours |
| `orphan_cleanup_interval_hours` | 6 | Scan every 1–72 hours, or set 0 to disable. Periodic cleanup skips directories and protects active and journaled paths. It uses a 24-hour minimum age for workspace files. |
| `smart_frame_avoid_black` | on | In the Video tab, retry dark frames at +3 and +6 seconds within the extraction budget |

Owners can use `/qexport dm` for a private snapshot or `/qexport` for ordinary JSON in the current chat. Start the bot privately first so it can send DMs. Reply to the document with `/qimport merge` or `/qimport replace`. Compressed and expanded inputs are each limited to 25 MiB. Portable backups include queue entries, metadata, batches, failed jobs, settings, presets, autorules and quarantine. Media files, credentials and the full SQLite database are separate.

### Encoding, Media Tools & Fallback

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `AUTO_SAMPLE` | bool | `False` | Auto-generate & upload a screenshot-synced highlight reel after completed encodes |
| `AUTO_SAMPLE_MIN_DURATION` | int | `90` | Minimum video duration (seconds) required to trigger `AUTO_SAMPLE` (shorter videos skip cleanly) |
| `AUTO_SAMPLE_ARGS` | str | `-res 720 -q 26` | Style/quality flags (`-res`, `-q`, `-mute`, `-fast`, `-nostamp`) passed to smart auto-sample generation |
| `AUTO_SHEET` | bool | `False` | Auto-generate & upload a `4x4` tiled contact sheet photo after completed encodes |
| `AUTO_SPLIT_2GB` | bool | `True` | Automatically split Telegram uploads > `1.95 GiB` into lossless keyframe-aligned parts (Turbo still receives full file) |
| `STALL_TIMEOUT_SEC` | int | `300` | Alert with Retry/Skip/Snooze buttons if active FFmpeg has zero CPU/output progress for N seconds (`0` disables) |
| `FFMPEG_NICE` | int | `10` | POSIX `nice -n <val>` priority increment for FFmpeg (`0`–`19`; `0` disables; safely ignored on Windows) |
| `INTER_JOB_COOLDOWN_SEC` | float | `0` | Optional breathing cooldown (seconds, `0`–`300`, e.g. `15`–`30` on Railway) between consecutive queued jobs |
| `HW_SW_FALLBACK` | bool | `True` | Auto-retry with software encoder (`libx265`/`libx264`/`libsvtav1`) if HW encoder fails at startup (`0` frames) |
| `SMART_REMUX_IF_MATCH` | bool | `False` | Opt-in: swap `-c:v` to `copy` if input matches target codec, within bitrate/height ceilings, and no active video transform applies |
| `SMART_REMUX_MAX_KBPS` | int | `2500` | Maximum source video bitrate (kbps) eligible for Smart Remux v2 (`0` disables bitrate ceiling) |
| `SMART_REMUX_MAX_HEIGHT` | int | `1080` | Maximum source video height (px) eligible for Smart Remux v2 (`0` disables height ceiling) |
| `AUTO_CGROUP_TUNE` | bool | `True` | Proactively cap FFmpeg `-threads`, `libx265` pools/frame-threads, and `libsvtav1` LP to real container cgroup RAM/vCPU limits |
| `PIPELINE_OVERLAP` | bool | `False` | Opt-in 3-stage overlapped pipeline: upload validated Job N in background while Stage 2 encodes Job N+1 (disk-safe, live `/settings` toggle) |
| `HDR_MODE` | str | `auto` | Auto HDR10/HLG → SDR tonemapping guard (`auto`, `hable`, `mobius`, `preserve`, `off`; overridable per job via `-tonemap`) |
| `AUTO_CROP` | bool | `False` | Enable 3-point consensus black-bar auto-cropping globally (overridable per job via `-autocrop`) |

### User Management

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `TEMP_USERS` | str | "" | Space-separated user IDs with temporary access |
| `NO_TEMP_PM` | bool | False | Restrict temporary users to group usage only |
| `DEV` | int | 0 | Developer user ID (special dev commands access) |

### Caption / Naming

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `CUSTOM_RENAME` | str | None | Custom file renaming pattern |
| `FILENAME_AS_CAPTION` | bool | False | Use filename as caption |
| `CAP_DECO` | str | `✧` | Emoji/symbol decorator before captions |
| `C_LINK` | str | `@ANi_MiNE` | Channel/group link in captions |
| `RELEASER` | str | `A-M\|ANi-MiNE` | Release group name(s) |
| `USE_CAPTION` | bool | True | Enable caption generation |
| `EXTENDED_CAPTIONS` | bool | True | Enable extended caption formatting |
| `MI_IN_CAPTION` | bool | True | Include MediaInfo in captions |
| `NO_BANNER` | bool | False | Disable banner in captions |

### Download Configuration

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `CACHE_DL` | bool | False | Cache downloads ahead using disk-aware `CACHE_DL` v2 prefetcher |
| `CACHE_DL_MAX_ITEMS` | int | 2 | Max queued items prefetched ahead when `CACHE_DL=True` (`1`–`5`; disk-aware) |
| `DUMP_LEECH` | bool | True | Auto-dump leeched files to bot PM/log channel |
| `DUMP_CHANNEL` | int | 0 | Channel ID for dumping leeched files |
| `DL_STUFF` | str | None | Comma-separated links to auto-download on startup |
| `ARIA2_PORT` | int | 6800 | Aria2 RPC port |
| `ARIA2_DL_TIMEOUT` | int | 0 | Aria2 download timeout (seconds, 0=unlimited) |
| `QBIT_PORT` | int | 8090 | qBittorrent primary port |
| `QBIT_PORT2` | int | 9090 | qBittorrent secondary port |
| `QBIT_DL_TIMEOUT` | int | 0 | qBittorrent download timeout (seconds, 0=unlimited) |
| `QBIT_TIMEOUT` | int | 20 | qBittorrent connection timeout |
| `TG_DL_CLIENT` | str | `wzgram` | Legacy setting. Downloads share the wzgram client. |
| `TG_UL_CLIENT` | str | `wzgram` | Legacy setting. Uploads share the wzgram client. |
| `MAX_CONCURRENT_TRANSMISSIONS` | int | `2` | Maximum concurrent file transmissions for client MTProto transfers (allowed: 1-16; safe baseline: 1-3) |
| `TELEGRAM_GETFILE_CONCURRENCY` | int | `2` | Low-level `upload.GetFile` RPC concurrency ceiling (allowed: 1-8; safe limit: 1-2; uploads bypass) |
| `TELEGRAM_GETFILE_MIN_INTERVAL` | float | `0.08` | Base pacing interval (seconds) between successive `upload.GetFile` RPCs (0.0-2.0) |
| `TELEGRAM_GETFILE_ADAPTIVE` | bool | `True` | Enable AIMD dynamic concurrency & pacing backoff on `upload.GetFile` FloodWaits/disconnects |
| `TELEGRAM_GETFILE_MAX_INTERVAL` | float | `1.5` | Upper cap (seconds) for dynamic `upload.GetFile` AIMD pacing interval during backoff |
| `TELEGRAM_GETFILE_RECOVERY_STREAK` | int | `20` | Consecutive clean `upload.GetFile` RPCs required before stepping AIMD pacing/concurrency back up |
| `TELEGRAM_DOWNLOAD_CONCURRENCY` | int | `1` | Bounded file-level simultaneous Telegram download tasks (allowed: 1-10; foreground preempts `CACHE_DL`) |
| `TELEGRAM_UPLOAD_CONCURRENCY` | int | `2` | Bounded file-level simultaneous Telegram upload tasks (allowed: 1-10; unthrottled by `GetFile` AIMD) |

### Forward Channel

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `FCHANNEL` | int | 0 | Channel ID for auto-forwarding encoded videos |
| `FCHANNEL_STAT` | int | 0 | Message ID in forward channel for live status updates |
| `FCODEC` | str | None | Codec info to display in forwarded posts |
| `FSTICKER` | str | None | Sticker file ID for forwarded channel posts |
| `FBANNER` | bool | False | Increase banner frequency in forward channel |

### RSS

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `RSS_CHAT` | str | `0` | RSS destination chat ID(s) |
| `RSS_DELAY` | int | 60 | RSS polling interval (seconds) |
| `RSS_DIRECT` | bool | True | Auto-process RSS items directly |

### AniList / Metadata

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `USE_ANILIST` | bool | True | Enable AniList metadata fetching |
| `THUMBNAIL` | str | None | URL for default thumbnail |

### Error Reporting, Logging & Display Controls

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `REPORT_FAILED` | bool | True | Enable failure reporting (enables both DL and ENC) |
| `REPORT_FAILED_DL` | bool | False | Report failed downloads |
| `REPORT_FAILED_ENC` | bool | False | Report failed encodes |
| `LOG_LEVEL` | str | `INFO` | Bot logging level (`INFO`, `DEBUG`, `WARNING`, `ERROR`) |
| `LOG_VERBOSE` | bool | False | Enable verbose third-party MTProto/HTTP library logs |
| `DISPLAY_TIMEZONE` | str | `Africa/Cairo` | IANA timezone for local 12-hour completion clocks (`Ends ~03:05 PM`) |
| `SHOW_FINISH_CLOCK` | bool | True | Append predicted finish clock to progress & queue ETAs |
| `DISK_MIN_FREE_GB` | float | `2.0` | Minimum free disk space (GB) before pausing pre-download & active FFmpeg (`0` disables) |
| `QUIET_MODE` | bool | False | Suppress per-file progress/upload cards and post a single batch digest |
| `QUIET_DASHBOARD` | bool | True | Pin and refresh a single live Quiet Mode summary message (`<= 1` edit / 60s) |
| `BLOAT_GUARD` | bool | False | Abort upload & mark failed when encoded size >= `MAX_OUTPUT_RATIO` of source |
| `MAX_OUTPUT_RATIO` | float | `0.98` | Maximum allowed output/input ratio when `BLOAT_GUARD=True` |
| `ENCODE_WINDOW` | str | `""` | Daily active encode window in Cairo time (`HH:MM-HH:MM`, e.g. `01:00-09:00`) |
| `DAILY_DIGEST_TIME` | str | `""` | Optional daily Cairo-time 24h digest schedule (`HH:MM`, e.g. `09:00`; configure live via `/digest`) |

### Telegram API

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `FLOOD_SLEEP_THRESHOLD` | int | 600 | Telegram flood wait threshold (seconds) |
| `TELEGRAPH_API` | str | `https://api.telegra.ph` | Telegraph API URL |
| `TELEGRAPH_AUTHOR` | str | None | Telegraph author (format: `name\|url`) |

### Updates

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `ALWAYS_DEPLOY_LATEST` | bool | False | Auto-update from upstream on startup |
| `ALWAYS_UPDATE_PY_REQ` | bool | False | Reinstall Python requirements during update |
| `UPSTREAM_REPO` | str | `https://github.com/Nubuki-all/Enc` | Upstream repository URL |
| `UPSTREAM_BRANCH` | str | `main` | Upstream branch |

### Advanced

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `COMPATIBILITY_MODE` | bool | True | Enable compatibility mode for downloads |
| `PAUSE_ON_DL_INFO` | bool | True | Pause to display download info |
| `FINISHED_PROGRESS_STR` | str | `█` | Progress bar completed character |
| `UN_FINISHED_PROGRESS_STR` | str | `░` | Progress bar incomplete character |
| `TELEGRAM_MESSAGE_EDIT_MIN_INTERVAL` | float | `30.0` | Minimum interval (seconds) between background progress edits |
| `PROGRESS_UPDATE_INTERVAL` | float | `30.0` | Periodic FFmpeg/upload progress edit cadence (seconds) |
| `PROGRESS_MIN_PERCENT_DIFF` | float | `1.0` | Minimum percentage delta to emit progress updates |
| `OVR` | str | None | Legacy override parameter (unused) |
| `DYNO` | str | None | Legacy Heroku dyno identifier (unused) |

## Railway Deployment

### Setup

1. Create a new Railway project
2. Connect your GitHub repository (fork of Enc-v2)
3. Navigate to: **Service → Variables**
4. Add the required environment variables (see below)
5. Deploy

### Required Railway Variables

**Core (Required):**
```
APP_ID=your_app_id
API_HASH=your_api_hash
BOT_TOKEN=your_bot_token
OWNER=your_user_id
```

**Upload Mode (Choose One):**

*Option 1: Telegram only (default)*
```
(no additional variables needed)
```

*Option 2: TurboViPlay only*
```
UPLOAD_TARGETS=turbo
TURBO_API_KEY=your_turbo_api_key
```

*Option 3: Both Telegram and TurboViPlay*
```
UPLOAD_TARGETS=telegram,turbo
TURBO_API_KEY=your_turbo_api_key
```

*(Legacy `UPLOAD_MODE=turbo|both` is also still accepted when `UPLOAD_TARGETS` is unset.)*

**Optional but Recommended:**
```
LOG_CHANNEL=-1001234567890
DATABASE_URL=mongodb+srv://user:pass@cluster.mongodb.net
```

### Railway Notes

- Railway uses Docker deployment (Dockerfile included)
- FFmpeg is installed automatically during build
- No persistent storage by default (use MongoDB for queue persistence)
- The bot creates temporary directories: `downloads/`, `encode/`, `temp/`, etc.
- Start command: `bash run.sh` (auto-runs update check + bot start)

### Railway-Specific Considerations

- **Ephemeral filesystem:** Files are lost on restart. Use `DATABASE_URL` for queue persistence.
- **Memory limits:** Railway free tier has memory constraints. Monitor with `/status` command.
- **Timeout:** Railway may restart inactive services. The bot handles reconnection automatically.
- **Torrents:** Aria2 and qBittorrent are installed but may have limited bandwidth.

## Live controls and smart intake

**Overview** shows the active job, progress, speed, bitrate and ETA. Pause and Resume control the running FFmpeg process. Cancel stops the current download or encode. Choose **Cancel & requeue** to move it to the end and keep its settings.

**Queue** accepts direct media URLs. Use **Probe First** to inspect the streams and suggested preset before enqueueing. The probe reads up to 8 MiB from each end of a range-capable file. Files with metadata outside the sampled ranges may need a local probe. You can set a rename, a ladder such as `720p,480p`, or a target such as `150MB`.

- Use `/l -yt -q 720 URL` or the yt-dlp selector for a public video page. The height limit defaults to 1080p. The isolated downloader accepts a single combined stream, including native HLS. Live streams, external downloaders, JS runtimes and separate video/audio merges are disabled. Availability depends on the provider and its available formats.
- Use `/qbulk sort episode` or **Sort Episodes** for natural episode order. This preserves priority lanes, protected jobs and the original torrent file indices.
- Use `/stats 7d`, `/stats 30d` or `/stats all` for a Telegram summary. **Analytics** ranks presets and codecs from retained history and failure records. Efficiency weights savings at 50%, SSIM at 30% and speed at 20%, then applies the success rate. Missing SSIM uses 0.90 for scoring. Recommendations use installed presets with at least two similar completed jobs, falling back to media profile rules.

**Operations** accepts trusted `.json` and `.json.gz` backups. Both the multipart request and expanded JSON are limited to 8 MiB. Select merge or replace, review the dry run and confirm to apply. Replace preserves active and in-flight jobs. Review any custom FFmpeg templates before importing.

### Webhook delivery

Keep `bot_state.sqlite3` on persistent storage for named subscriptions. In **Operations**, choose JSON, Discord or Slack, select events, save and run a test. Use the dashboard for signing secrets. The list masks endpoint paths and secrets. Changing the URL clears the previous signing secret unless you provide a new one.

The owner can also use `/webhook save NAME FORMAT URL [events,csv]`, `/webhook list`, or `/webhook test NAME`. Use `enable`, `disable` or `delete` in place of `test` to manage a subscription. Treat webhook URLs as credentials. Avoid posting them in group chats.

Events include `encode_completed`, `encode_failed`, `quarantined`, `queue_drained` and `disk_guard`. JSON receivers can verify `X-Enc-Signature` against `sha256=` followed by the lowercase hexadecimal HMAC-SHA256 of the exact request bytes with the UTF-8 secret. Delivery is best effort with four workers, 128 pending deliveries, a ten-second timeout and up to two retries. Pending notifications can be lost on restart or when the queue fills.

## Commands

All commands accept `-h` / `--help` for built-in flag documentation, and the full command menu is auto-registered with Telegram on startup via `set_bot_commands` from `bot/utils/bot_commands.py`. When `CMD_SUFFIX` is configured, append the suffix to every command name. Commands marked **`@pyro`** are registered on the Pyrogram/wzgram client handler.

### Queue & Encode

| Command | Aliases & Prefixes | Description |
|---------|--------------------|-------------|
| `/add` | `/releech` | Re-add replied media or replied leech command to queue (supports `-pre`, `-target`, `-pri`, `-tonemap`, `-autocrop`, `-norm`, `-hardsub`, `-spoiler`, `-wm`) |
| `/leech` | `/l` | Queue direct HTTP link or torrent link via Aria2 |
| `/qbleech` | `/ql` | Queue magnet/torrent via qBittorrent |
| `/select` | `/s` | Select files in an active batch preview |
| `/list` | `!list` | List all files and indices inside a magnet/torrent |
| `/queue` | `!queue` | List queue (with Queue ETA, Finish Clock & `[🛠 Manage Queue]` inline manager) or edit (`-e`), promote (`-f`), parse (`-p`), dry-run (`-dry`) |
| `/top` | `!top` | Promote pending queue index `N` to run next (pos 1) |
| `/sortq` | `!sortq` | Sort pending queue items (`size\|dur\|name\|series [asc\|desc]`), preserving active slot 0 |
| `/move` | `!move` | Move pending item from slot `a` to slot `b` (`/move 3 1`) |
| `/qplan [limit or all] [detail]` | — | Estimate queue completion, input/output GB and savings. Defaults to 50 jobs. Add `detail` for the five longest estimates. |
| `/qfilter` | `!qfilter` | Filter large queues by filename/regex/preset/size/target/priority/range with 1-tap bulk actions |
| `/qbulk` | `!qbulk` | Atomic bulk queue mutation (`top\|bottom\|del\|preset\|target\|pri <expr>`) with 10m `/qundo` |
| `/qundo` | `!qundo` | Revert last `/qbulk` or `/qfilter` bulk change within 10 minutes |
| `/qexport` | `!qexport` | Export versioned UTF-8 JSON backup (`queue`, `queue_meta`, `failed_jobs`, `presets`, `autorules`, `settings`) as Telegram document |
| `/qimport` | `!qimport` | Restore replied `/qexport` JSON or gzip JSON backup (`merge` default or `replace`, deduplicating by `queue_id` & `file_unique_id`) |
| `/batch` | `/gb` | View or trigger live preview for queued batches |
| `/pause` | `/lock` | Pause/unpause bot encoding globally (`0` = indefinite, `off` = resume) |
| `/cancel` | `/skip` | Cancel active Stage 2 FFmpeg encode or download without interrupting an active Stage 3 upload |
| `/failed` | — | Inspect failed encode jobs (`retry [transient]` / `clear [permanent]` subcommands & inline buttons) |
| `/clear` | — | Remove specific queue index, range (`1-3`), or `all` (auto-saves pre-clear local JSON backup; 60s confirm unless `-y` / `--force`) |
| `/clean` | `/cancelall` | Cancel active encodes and clean temp/aria2/qbit files (60s confirm unless `-y` / `--force`) |

*(Auto video/document ingestion in PM or enabled groups is also handled automatically `@pyro`.)*

### Media Utilities & File Operations

| Command | Aliases & Prefixes | Description |
|---------|--------------------|-------------|
| `/sample` | `/highlights`, `/hl` | Generate highlight montage (`-t 60 -n 6 -trim 5 -q 26 -res 720`, `-fast`, `-mute`, `-sync`, `-stamp`/`-nostamp`, `-auto on\|off\|status\|min <sec>`) |
| `/sheet` | — | Generate `R×C` tiled contact sheet (`4x4` default, `-doc` PNG, `-auto on\|off\|status`) |
| `/crftest` | — | Benchmark CRF values (`24,27,30`) on multi-point slices with projected size & `[Apply CRF X]` buttons |
| `/norm` | — | Fast video-copy + EBU R128 2-pass linear audio loudness normalization (`-i -16 -tp -1.5 -lra 11 -c aac\|opus\|flac -stereo`) |
| `/hardsub` | — | Burn embedded (`[idx\|lang]`) or staged external `.srt`/`.ass` subtitles into video (with MKV font attachment extraction & Arabic/Unicode font support) |
| `/compare` | — | Sample 3×4s clips (20%/50%/80%) for SSIM/PSNR/auto-libvmaf + lossless Pillow 2×2 zoomed 1:1 pixel-crop PNG (`Source` vs `Encoded`, auto-compares cached/recorded source or 2-step reply) |
| `/trim` | — | Cut time range (`/trim 01:24 03:50 [-enc]`) or chapter (`/trim -ch N`, `-chapters`) |
| `/split` | — | Split video by minutes (`-m 10`) or chapters (`-ch`) and upload sequentially |
| `/tracks` | — | Interactive stream inspector (`ffprobe`), track toggle buttons, instant remux, per-job `-map` override & `/tracks rule` auto-selector |
| `/diff` | — | Show Before → After technical diff card for latest (or Nth recent) completed encode |
| `/abtest A B [C] [D] [#slot] [--dur 30] [--at 35]` | — | Compare 2–4 presets on a replied video. Use `current` for the active template. Owners can specify a zero-based queue slot. |
| `/history` | `/estats` | Search with `/history search words`, view the completed encode ledger, `/history stats [7d\|30d\|all]` analytics, `/history chart` Pillow graph, or `clear` |
| `/download` | `/dl`, `!download`, `!dl` | Download replied file or link to workspace |
| `/upload` | `/ul`, `!upload`, `!ul` | Upload local file/folder or remote link to Telegram |
| `/rename` | `/rn`, `!rename`, `!rn` | Download, parse/rename filename & caption, and re-upload |
| `/mux` | `!mux` | Remux or transcode replied video with custom FFmpeg args |
| `/mediainfo` | `/m` | Generate full Telegraph MediaInfo report for replied file/link |
| `/forward` | `/fforward` (`@pyro`) | Forward replied message to `FCHANNEL` |

### Encoding controls and maintenance

Owners can inspect `/settings intel` and change a value with `/settings set KEY VALUE`. The same keys participate in settings export, import and restart restoration. Start with one feature at a time. All optional processing and reordering is off initially.

Open **Quick Profiles** in `/settings` or use `/settings profile railway_balanced`. Profiles replace scalar intel settings and preserve custom categories. `safe_default` restores defaults, `railway_balanced` enables metadata-only detection and lightweight video and queue policies, `max_quality` enables quality retries and automatic tuning, and `fast_throughput` favors remuxing and quick jobs. Use `/settings reset KEY` for a single value or `/settings reset intel` for all scalar intel settings.

- **Categories.** Inspect `/autorule category list`. Add a literal keyword with `/autorule category add tutorials "python course"` and bind options with `/autorule category bind tutorials preset=fast720 aq_mode=2 deblock=-1,-1 crf_delta=-1 auto_spoiler=false`. Use `preset=reset` to unbind. Remove a term with `/autorule category remove tutorials "python course"` or omit the term to remove the category override. Preview routing with `/autorule preview category=anime,gaming -> preset=anime10`. Explicit job flags take priority over rules and category bindings. Turning classification off still allows metadata matches for configured rules and spoilers.
- **Sampling.** Choose `quality`, `balanced` or `compact` for `sample_crf_profile`. Optional probes require `sampling_min_free_ram_mb` (128) free. The duration tolerance for the sanity gate defaults to 2.5%.
- **Visual privacy.** `visual_diff_delivery` accepts `dm_only`, `log_only` or `both`. Choose `nsfw_only`, `always` or `off` for `visual_diff_spoiler`. Local keywords can miss sensitive media. Use `always` for reliable masking on supported clients. Choose 2–4 rows with `visual_diff_frames` and enable `visual_diff_hd` for 480px panels.
- **Search.** Combine words and filters, for example `/history search episode cat:anime preset:anime10 min_saved:20 max_ssim:0.95 remux:no page:2`. Use `/failed quarantine` to review failure counts and replay or drop jobs. Clearing all held entries requires confirmation.
- **Video.** Enable `smart_fps_cap` to cap rates above `smart_fps_max` (60). Independent switches include `auto_rotation_fix`, `preserve_color_tags`, `stream_faststart_gop`, `auto_deinterlace` and `auto_edge_trim`. Trimming requires coincident black video and silence, a single audio track and at least 60 seconds of material. The default total trim limit is 15% (`edge_trim_max_pct`).
- **Compression.** `smart_low_bitrate_bypass` can copy compatible 4:2:0 video with AAC audio. The defaults for 480p, 720p, 1080p and 4K are 400, 700, 1200 and 4000 kbps. Set `low_bitrate_codecs` to `modern_only` for HEVC/AV1/VP9, `h264_plus` to include H.264, or `any` to also include compatible MPEG-4 Part 2 streams. `sample_crf_tuner` uses three short encodes for eligible CRF jobs. `content_classifier_mode` accepts `off`, `detect_only` or `auto_tune`. Categories are local estimates. Auto-tune preserves explicit x265 parameters.
- **Tracks.** Try `/settings set audio_lang_filter eng,ara,jpn`. If no language matches, the default or first audio stream survives. Use `off` to clear a filter. Enable `subtitle_hygiene` for container-aware text conversion and MP4 bitmap exclusion. `subtitle_lang_filter` optionally limits languages. Explicit custom mappings and complex filter graphs can prevent automatic changes.
- **Verification.** `post_encode_sanity_gate` starts on. It checks frames, duration and required audio. `auto_quality_check` measures sampled SSIM and PSNR. Below `quality_ssim_threshold` (0.93), `auto_quality_retry` permits one lower CRF, CQ or QP candidate by default. Set `quality_max_retries` to 2 for a second attempt. Each step lowers the value by `quality_retry_crf_step` (2) down to `quality_min_crf` (18). `auto_visual_diff` sends a comparison directly to the requester with owner fallback. `visual_diff_log_channel` additionally shares the image with the log channel. Leave this off for private media.
- **Queue.** `queue_dedup_enabled` adds title, duration and size matching to existing ID checks. Use Force Enqueue for an intentional duplicate. `series_grouping_enabled` orders numbered parts. `quick_wins_first` prefers jobs up to `quick_wins_max_mb` (150) with a configurable `quick_wins_fairness_streak` (3). `day_night_size_split` uses `day_night_heavy_mb` (1024) and the existing night window. Estimates in `/qplan` assume serial work and use historical rates when available.
- **Failures.** Permanent failures count across manual replays. The default `quarantine_max_failures` is 3. Owners can use `/failed quarantine [page]`, `/failed replay ID`, `/failed replay all`, `/failed quarantine clear ID` or `/failed quarantine clear all confirm`. Replay preserves the count until success. Keep the workspace on persistent storage or configure MongoDB for redeploys.
- **Maintenance.** Use `/pause drain` and wait for the owner notification before deploying. `/pause cancel` or `/pause off` releases the drain without clearing unrelated pauses. `/abtest` needs an idle worker and downloads the source into a temporary directory. The serial comparisons share a five-minute budget including acquisition and measurements. The winner maximizes SSIM per MB. Owner-only activation buttons expire after ten minutes.

### Presets, Automation, Naming & Filters

| Command | Aliases | Description |
|---------|---------|-------------|
| `/settings` | — | Interactive tabbed live Control Panel (Pipeline, Media, Uploads, Guards, Perf — including `Pipeline Overlap`) persisted in `.settings.json` + `export`/`import` |
| `/preset` | — | Manage named FFmpeg presets (`stats`, `save [--check]`, `load`, `del`), inline switcher, `-pre <name>` & `-target tg2g\|500M` job flags |
| `/autorule` | — | Declarative auto-rule router (`list`, `add <matchers> -> <actions>`, `del <idx>`, `test` on replied video) persisted in `.autorules.json` + MongoDB |
| `/capfmt` | — | Safe non-eval caption template engine (`show`, `set <template>`, `reset`, `test`) supporting 27 metadata tokens, `{?token}...{/token}` conditionals & UTF-16 clamping |
| `/cleanname` | — | Toggle smart filename cleaner (`on\|off`) stripping website spam prefixes, redundant old codec tags, and excessive separators |
| `/testcmd` | — | Dry-run validate an FFmpeg template/preset against a 0.5s synthetic lavfi clip before saving |
| `/spoiler` | — | Toggle Spoiler Privacy Mode across videos, galleries, contact sheets (photo) & samples (`on\|off\|status`, or per-job `-spoiler`) |
| `/wm` | — | Configure optional text or PNG logo watermark overlay (`text\|set\|pos\|opacity\|on\|off\|clear`, or per-job `-wm`) |
| `/get` | — | Display active FFmpeg encoding preset (`-2`, `-3`, `-4` for multi-pass) with `copy_text` button |
| `/set` | — | Set custom FFmpeg encoding command (`-2`..`-4` for multi-pass; add `--check` to dry-run validate before saving) |
| `/reset` | — | Reset active FFmpeg command back to env default |
| `/mget` | — | View currently configured post-encode `mux_args` with `copy_text` button |
| `/mset` | — | Set custom post-encode muxing args, or `/mset reset` to reset/unset (no `/mreset` command exists) |
| `/setrename` | — | Configure, check (`-c`), delete (`-d`), or reset (`-r`) custom rename format |
| `/name` | — | Add anime name filter rule (`match\|replace\|cap\|banner`) |
| `/vname` | — | View configured anime name rules |
| `/delname` | — | Delete an anime name rule by rule string or index |
| `/filter` | — | Configure global filename remove string (`-rm`), file tag (`-tf`), caption tag (`-tc`) |
| `/vfilter` | — | View active global filter settings |
| `/delfilter` | — | Delete global filter configuration |
| `/parse` | — | Toggle `anilist`, `caption`, `smart_remux`, `hw_fallback`, or `bloat_guard` (`on`/`off`/status) |
| `/showthumb` | — | View saved custom/dynamic/temp thumbnails (send photo in PM or groupenc chat to save) |
| `/delthumb` | — | Delete the saved custom thumbnail and persist deletion across restarts |

### RSS, Anime & System Admin

| Command | Aliases | Description |
|---------|---------|-------------|
| `/rss` | — | Subscribe (`-s`), list (`-l`), edit (`-e`), fetch (`-g`), or delete (`-d`) RSS feeds |
| `/anime` | — | Search anime details via AniList (`-m` for MAL ID) |
| `/airing` | — | Fetch next episode airing schedule via AniList |
| `/start` | `/help` | Start bot overview and interactive help/commands panel |
| `/ping` | — | Measure bot response latency |
| `/status` | — | View CPU, RAM, disk, swap, network, uptime, git commit & Queue Total ETA |
| `/health` | — | Live container cgroup RAM/vCPU, AIMD, Upload Worker & queue health dashboard |
| `/disk` | — | Interactive workspace disk usage breakdown & safe temp / idle cleanup |
| `/quiet` | — | Toggle Quiet Mode & 60s pinned live dashboard (`on`/`off`/`status`/`dashboard on\|off`) |
| `/window` | — | Schedule daily Cairo-time active encode window (`HH:MM-HH:MM`, `off`, `status`) |
| `/digest` | — | Schedule daily Cairo-time 24h encode summary digest (`HH:MM`, `now`, `off`, `status`) |
| `/v` | — | Manage filename versioning tags (`v2`, `v3`, etc.) |
| `/groupenc` | — | Toggle encoding & thumbnail saving inside groups |
| `/permit` | — | Grant temporary bot access to user or chat |
| `/unpermit` | — | Revoke temporary access |
| `/logs` | — | Upload `Logs.txt` or filter live (`-t [N]`, `-e [N]`, `-g <pattern>`, `-s` summary) |
| `/restart` | — | Clean workers and restart bot process safely |
| `/update` | (`@pyro`) | Pull latest git updates and restart bot |
| `/nuke` | — | Force-terminate bot, torrents, and temp directories (60s confirm unless `-y` / `--force`) |

### `@BotFather` Command List (Auto-Registered on Startup)

All 80 commands below are automatically registered with Telegram on startup via `set_bot_commands` (sourced from `BOT_COMMANDS` in `bot/utils/bot_commands.py`), so manual `@BotFather` `/setcommands` pasting is no longer needed:

```text
start - Start bot and open interactive help menu
help - Show help and command reference
ping - Check bot latency and responsiveness
status - Show server CPU, RAM, disk, uptime, and queue ETA
health - Show live container cgroup, AIMD, and pipeline health
queue - View, edit, promote, or dry-run the encode queue
add - Re-add replied media or leech command to queue
ladder - Queue multi-resolution ladder encode from one download
leech - Queue direct HTTP or torrent URL via Aria2
qbleech - Queue magnet or torrent via qBittorrent
select - Select files from an active batch preview
list - List files and indices inside a magnet or torrent
top - Promote queued job index to run next
sortq - Sort pending queue by size, duration, name, or series
move - Move a pending queue item to another slot
qplan - Estimate queue runtime and storage savings
qfilter - Filter large queues with one-tap bulk actions
qbulk - Run atomic bulk queue edits with 10m undo
qundo - Revert the last bulk queue edit within 10 minutes
qexport - Export UTF-8 JSON backup of queue and config
qimport - Restore JSON queue backup (merge or replace)
batch - View or live-preview queued batches
pause - Pause or unpause encoding globally
cancel - Cancel active encode or download safely
failed - Inspect, retry, or clear failed encode jobs
clear - Remove queue index, range, or all with backup
clean - Stop active encodes and wipe workspace files
sample - Generate multi-clip highlight sample montage
sheet - Generate tiled thumbnail contact sheet
crftest - Benchmark CRF values with projected output sizes
norm - Normalize audio with EBU R128 2-pass loudnorm
hardsub - Burn embedded or external SRT/ASS subtitles
compare - Run SSIM/PSNR/VMAF and 2x2 zoomed visual compare
trim - Cut a time range or chapter from a video
split - Split video by minutes or chapters
tracks - Inspect or toggle streams and auto-track rules
diff - Show before and after technical diff of an encode
abtest - Compare 2–4 presets on a short clip
probe - Inspect media streams, HDR, chapters, and preset advice
history - View completed encode ledger, stats, and charts
download - Download replied file or link to workspace
upload - Upload local file, folder, or URL to Telegram
rename - Download, parse or rename, and re-upload video
mux - Remux or encode replied video with custom flags
mediainfo - Generate Telegraph MediaInfo report
forward - Forward replied message to forward channel
web - Sign in to the dashboard or revoke sessions
settings - Open interactive live settings panel and JSON sync
preset - Switch, save, or delete named encoding presets
autorule - Manage declarative auto-routing rules for media
capfmt - Configure rich non-eval caption templates
cleanname - Toggle smart spam and codec filename cleaner
testcmd - Dry-run validate FFmpeg command on synthetic clip
spoiler - Toggle Spoiler Privacy Mode across uploads
wm - Configure optional text or PNG watermark overlay
get - Show active FFmpeg encoding command
set - Set custom FFmpeg encoding command
reset - Reset active FFmpeg command to default
mget - View active post-encode mux arguments
mset - Set or reset post-encode mux arguments
setrename - Configure custom filename rename template
name - Add anime title replacement rule
vname - View anime title replacement rules
delname - Delete an anime title replacement rule
filter - Set global filename remove and tag filters
vfilter - View active global filename filters
delfilter - Delete global filename filters
parse - Toggle AniList, caption, smart remux, and guards
showthumb - Display saved thumbnails
delthumb - Delete saved custom thumbnail
rss - Subscribe, list, edit, fetch, or delete RSS feeds
anime - Fetch anime metadata from AniList
airing - Get anime episode airing schedule
disk - View workspace disk usage and run safe cleanup
quiet - Toggle Quiet Mode and 60s pinned live dashboard
window - Schedule daily active encode window
digest - Schedule or send 24h encode summary digest
v - Toggle v2, v3, or v4 release tag on filenames
groupenc - Toggle auto-encoding and thumbnails in groups
permit - Grant temporary user or chat access
unpermit - Revoke temporary user or chat access
logs - Fetch Logs.txt, live error ring, or filtered logs
restart - Clean workers and restart bot safely
update - Pull latest git updates and restart bot
nuke - Force-stop bot, torrents, and temp directories
```

## TurboViPlay Configuration Details

### API Key
Obtain your API key from TurboViPlay dashboard. Set it in `TURBO_API_KEY`.

### Folder ID
Optional. If not set, uploads go to your root folder. Set `TURBO_FOLDER_ID` to organize uploads into a specific folder.

### Upload Server Discovery
The bot automatically fetches the dynamic upload server endpoint from TurboViPlay API and caches it for 30 minutes.

### Streaming Upload
Files are uploaded using aiohttp multipart streaming. The entire file is never loaded into RAM, making it safe for large files.

### Error Handling
- Transient failures (timeouts, 5xx errors, connection resets) are retried up to 3 times with exponential backoff
- Non-retryable failures (4xx errors, missing API key) fail immediately
- Upload server cache is invalidated on timeout to force refresh

## Local / VPS Deployment

### With Docker

```bash
# 1. Clone repository
git clone https://github.com/yourusername/Enc-v2.git
cd Enc-v2

# 2. Configure environment
cp .env.sample .env
# Edit .env with your variables

# 3. Build and run
docker build . -t enc
docker run enc
```

### Without Docker

**Requirements:**
- Python 3.10+
- FFmpeg, ffprobe, mediainfo
- Git

**Dependencies:**
```bash
# Install Python dependencies
pip3 install -r requirements.txt
pip3 install aria2p qbittorrent-api

# Configure environment
cp .env.sample .env
# Edit .env with your variables

# Run
bash run.sh  # normal mode
bash srun.sh # silent mode
```

## Stability Features

### FFmpeg Process Management
- **Process group isolation:** FFmpeg and child processes run in isolated process groups for reliable cleanup
- **Bounded stderr retention:** Stderr output limited to ~65KB to prevent RAM growth on verbose FFmpeg output
- **48-hour maximum runtime protection:** Prevents infinite stalls (no false positives from slow HEVC encodes)
- **Graceful termination:** SIGTERM → 10s wait → SIGKILL with full process group cleanup

### Validation Pipeline
- **Input validation:** Verify source file with ffprobe before encoding
- **Output validation:** Verify encoded file with ffprobe after encoding
- **Final validation:** Re-verify file immediately before upload (catches corruption between encode and upload)
- **No large-file bypass:** Validation failures always abort the job (no silent corruption uploads)

### Upload Reliability
- **Streaming upload:** TurboViPlay uploads stream from disk (bounded RAM regardless of file size)
- **Retry logic:** Exponential backoff for transient failures
- **Multi-destination isolation:** Failure in one destination doesn't abort others in `both` mode

### Resource Management
- **Cleanup diagnostics:** Failed cleanup operations are logged with context but remain non-fatal
- **Exception ordering:** Specific exceptions (OSError) handled before generic Exception to preserve error detail

## Troubleshooting

### Bot doesn't respond
- Check `BOT_TOKEN` is correct
- Verify bot is not paused (`/pause` command toggles)
- Check `LOCK_ON_STARTUP` is not True
- Verify `OWNER` user ID is correct

### Upload fails
- **Telegram:** Check bot has permission to send files in target chat
- **TurboViPlay:** Verify `TURBO_API_KEY` is valid
- Check file size limits (Telegram: 2GB for bots, TurboViPlay: check your account limits)

### Encoding fails
- Check FFmpeg command syntax in `FFMPEG` variable
- Verify FFmpeg is installed (`ffmpeg -version`)
- Check `/logs` for detailed error messages
- Review error classification in logs

### Queue not persisting
- Set `DATABASE_URL` for MongoDB persistence
- Without MongoDB, keep the working directory on persistent storage to retain SQLite state across redeployments.

### Railway deployment issues
- **Build fails:** Check Dockerfile syntax, ensure all dependencies in requirements.txt
- **Bot crashes:** Check memory usage with `/status`, consider upgrading Railway plan
- **Slow encodes:** Railway CPU is shared; adjust FFmpeg preset or consider VPS deployment

## Known Limitations

- **Telegram file size:** 2GB limit for bot uploads
- **Railway ephemeral storage:** Files lost on restart (use external storage for permanent files)
- **FFmpeg presets:** Some presets (e.g., `veryslow`) may exceed Railway timeout limits
- **Torrent support:** Requires aria2/qBittorrent configured and running

## Telegram Engine: wzgram

Enc-v2 uses [wzgram](https://github.com/rjriajul/wzgram) as its high-performance Telegram MTProto client engine, providing:
- **`warpcrypto` Native Acceleration:** Rust-based cryptographic engine accelerating MTProto AES-IGE and AES-CTR operations (>600 MB/s to >1.1 GB/s throughput, ~5,000x faster than pure Python).
- **Multi-Session Media Connection Pooling:** Automatic MTProto media session pooling for high-throughput uploads and downloads.
- **Parallel Chunk Streaming:** Multi-worker chunk transfers with dynamic TokenBucket rate limiting and backoff adaptation.
- **`uvloop` Integration:** Non-Windows deployments automatically utilize `uvloop` for ultra-fast asyncio event loop execution.

### Engine Benchmarking

To measure native engine throughput on your machine:
```bash
python scripts/benchmark_engine.py --payload-mb 50
```

To run a live MTProto transfer benchmark against your bot account:
```bash
python scripts/benchmark_engine.py --live --api-id <ID> --api-hash <HASH> --bot-token <TOKEN> --chat-id <CHAT_ID>
```

## Source

**Original:** [Danish CompressorQueue](https://github.com/1Danish-00/CompressorQueue)  
**Current:** Heavily modified fork with multi-destination uploads, stability improvements, and production hardening

## License

GNU General Public License v3.0 - See [LICENSE](LICENSE)

### Memory and retry controls

Under `/settings` → Maintenance, `prefetch_max_ram_pct` defaults to 80 (50–95 or 0 to disable). Prefetch waits while an encoder is active and RAM is at or above that percentage. SVT-AV1 gets a capped retry after an OOM. Enable `oom_codec_fallback` to allow a final 10-bit HEVC attempt. Enable `anomaly_alerts_enabled` for owner DMs after three failures or a drop below half the previous ten encodes’ average speed. Each alert type has a 30-minute cooldown.

Use `/preset stats` to compare retained history. Try `-pre hevc720_railway` for low-memory 720p HEVC. Owners can retry failed jobs with +2 CRF, copy mode or the Railway preset for 30 minutes. Quarantined entries remain under `/failed`.

Caption templates also support `{category}`, `{ssim}`, `{psnr}`, `{crf}`, `{fps}` and `{remux}`. Use `{?ssim}SSIM {ssim}{/ssim}` to omit unavailable scores.

### Railway dashboard

The dashboard starts automatically unless `WEB_DASHBOARD_ENABLED=false`. The port defaults to Railway’s `PORT`, then 8080. Set `WEB_DASHBOARD_PORT` to override it. Keep public access behind HTTPS. Send `/web` to the bot for a private five-minute login code and single-use link. Approve browser requests only when you initiated them. Use `/web status` to count sessions and `/web revoke` to disconnect them. The optional `WEB_DASHBOARD_TOKEN` enables token login and Bearer clients. Revoking sessions leaves that token valid.

Remembered sessions last 30 days. Mount persistent storage for `bot_state.sqlite3` to retain them across Railway redeploys. History playback streams linked Telegram messages. Compare frames during upload while the files exist. Queue accepts UTF-8 subtitles and public v1 torrents up to 5 MiB. Torrent uploads use the info hash for magnet discovery without forwarding tracker or web seed URLs.

Use `/login` to sign in for eight hours. The dashboard is at `/`. The only public status endpoint is `/healthz`. Enable Railway health checks on this route only when the dashboard is enabled. The bot continues running if the port cannot bind.

API clients can send `Authorization: Bearer <token>`. Browser mutations require a same-origin request with `X-Enc-Dashboard: 1`. Use JSON for controls and multipart form data for backup restore. Queue and quarantine actions use the current list revision and item ID. Refresh after a conflict. The dashboard stores no credentials in local storage.

### Single Telegram client

Commands, inline callbacks and media listeners share the wzgram bot session. Only the `pyro` session is opened. Existing `tele.session` files are ignored. The handler adapter has no independent connection or storage. The command menu supports aliases and the configured suffix.
