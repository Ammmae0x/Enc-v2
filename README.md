# ENC - Telegram Media Encoding Bot

[![pyLint](https://github.com/Nubuki-all/Tg-encoder/actions/workflows/pyLint.yml/badge.svg?branch=main)](https://github.com/Nubuki-all/Tg-encoder/actions/workflows/pyLint.yml)

A Telegram bot for automated video encoding with multi-destination upload support (Telegram and TurboViPlay).

## Features

- FFmpeg-based video encoding with customizable presets
- Multi-destination uploads: Telegram, TurboViPlay, or both
- Queue management for batch processing
- AniList integration for anime metadata
- RSS feed monitoring and auto-processing
- MediaInfo extraction and caption generation
- Persistent queue storage (MongoDB or local fallback)
- Download support: direct links, Telegram files, torrents (aria2/qBittorrent)
- Custom file renaming with pattern support
- Forward channel with live status updates
- Stability features: process group isolation, bounded memory, 48-hour watchdog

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

**Note:** MongoDB is optional. Without `DATABASE_URL`, the bot uses local JSON files for queue/config persistence.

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
| `CAP_DECO` | str | `◉` | Emoji/symbol decorator before captions |
| `C_LINK` | str | `@ANi_MiNE` | Channel/group link in captions |
| `RELEASER` | str | `A-M\|ANi-MiNE` | Release group name(s) |
| `USE_CAPTION` | bool | True | Enable caption generation |
| `EXTENDED_CAPTIONS` | bool | True | Enable extended caption formatting |
| `MI_IN_CAPTION` | bool | True | Include MediaInfo in captions |
| `NO_BANNER` | bool | False | Disable banner in captions |

### Download Configuration

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `CACHE_DL` | bool | False | Cache downloads for multi-encode scenarios |
| `DUMP_LEECH` | bool | True | Auto-dump leeched files to bot PM/log channel |
| `DUMP_CHANNEL` | int | 0 | Channel ID for dumping leeched files |
| `DL_STUFF` | str | None | Comma-separated links to auto-download on startup |
| `ARIA2_PORT` | int | 6800 | Aria2 RPC port |
| `ARIA2_DL_TIMEOUT` | int | 0 | Aria2 download timeout (seconds, 0=unlimited) |
| `QBIT_PORT` | int | 8090 | qBittorrent primary port |
| `QBIT_PORT2` | int | 9090 | qBittorrent secondary port |
| `QBIT_DL_TIMEOUT` | int | 0 | qBittorrent download timeout (seconds, 0=unlimited) |
| `QBIT_TIMEOUT` | int | 20 | qBittorrent connection timeout |
| `TG_DL_CLIENT` | str | `wzgram` | Telegram download client (`wzgram`/`pyrogram`/`telethon`) |
| `TG_UL_CLIENT` | str | `wzgram` | Telegram upload client (`wzgram`/`pyrogram`/`telethon`) |
| `MAX_CONCURRENT_TRANSMISSIONS` | int | `1` | Maximum concurrent chunk transmissions for client MTProto transfers |
| `TELEGRAM_GETFILE_CONCURRENCY` | int | `1` | Low-level upload.GetFile RPC transmission concurrency (allowed: 1-3) |
| `TELEGRAM_GETFILE_MIN_INTERVAL` | float | `0.25` | Minimum spacing interval between successive GetFile RPCs in seconds |
| `TELEGRAM_DOWNLOAD_CONCURRENCY` | int | `2` | Bounded file-level simultaneous download tasks (allowed: 1-10) |
| `TELEGRAM_UPLOAD_CONCURRENCY` | int | `2` | Bounded file-level simultaneous upload tasks (allowed: 1-10) |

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

### Error Reporting

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `REPORT_FAILED` | bool | True | Enable failure reporting (enables both DL and ENC) |
| `REPORT_FAILED_DL` | bool | False | Report failed downloads |
| `REPORT_FAILED_ENC` | bool | False | Report failed encodes |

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
| `FINISHED_PROGRESS_STR` | str | `🧡` | Progress bar completed character |
| `UN_FINISHED_PROGRESS_STR` | str | `🤍` | Progress bar incomplete character |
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
UPLOAD_MODE=turbo
TURBO_API_KEY=your_turbo_api_key
```

*Option 3: Both Telegram and TurboViPlay*
```
UPLOAD_MODE=both
TURBO_API_KEY=your_turbo_api_key
```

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

## Commands

```
start       - Check if bot is awake and get usage
restart     - Restart bot
update      - Update bot from upstream
bash        - Execute shell command
eval        - Evaluate Python code
peval       - Evaluate Pyrogram code
ping        - Ping bot
add         - Add video to queue
leech       - Add link to queue
qbleech     - Add magnet link to queue
select      - Select files in batch
permit      - Add temporary user
unpermit    - Remove temporary user
queue       - List current queue
batch       - Preview batches
list        - List files in magnet
forward     - Manually forward to fchannel
download    - Download file/link
upload      - Upload from directory/link
rename      - Rename file/link
mediainfo   - Get MediaInfo of file/link
mux         - Remux file
get         - Get current FFmpeg code
set         - Set custom FFmpeg code
reset       - Reset to default FFmpeg code
filter      - Manage filters
vfilter     - View filter
delfilter   - Delete filter
rss         - Manage RSS feeds
anime       - Get anime info (AniList)
airing      - Get airing info
setrename   - Set custom rename format
name        - Quick filter with anime title
vname       - List name filters
delname     - Delete name filter
status      - Get bot status
showthumb   - Show current thumbnail
parse       - Toggle parsing mode
groupenc    - Toggle group encoding
cancelall   - Clear downloads & queue
clear       - Clear queued files
logs        - Get bot logs
help        - Show help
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
- Without MongoDB, queue is lost on restart (local file fallback is write-only during runtime)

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
