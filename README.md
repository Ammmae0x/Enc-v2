<p align="center">
  <img src="docs/assets/enc-v2-banner.svg" alt="Enc-v2. Queue, encode, and deliver video from Telegram." width="100%">
</p>

<h1 align="center">Enc-v2</h1>

<p align="center"><strong>A Telegram bot and web dashboard for turning a media queue into finished video.</strong></p>

<p align="center">
  <a href="https://github.com/Ammmae0x/Enc-v2/actions/workflows/ci.yml"><img src="https://github.com/Ammmae0x/Enc-v2/actions/workflows/ci.yml/badge.svg?branch=main" alt="CI status for main"></a>
  <a href="./License"><img src="https://img.shields.io/badge/license-GPL--3.0-blue.svg" alt="License: GPL-3.0"></a>
  <a href="./CONTRIBUTING.md"><img src="https://img.shields.io/badge/python-3.11%2B-3776AB.svg?logo=python&amp;logoColor=white" alt="Python 3.11+"></a>
  <a href="./Dockerfile"><img src="https://img.shields.io/badge/FFmpeg-8.x-007808.svg?logo=ffmpeg&amp;logoColor=white" alt="FFmpeg 8.x"></a>
  <a href="./ruff.toml"><img src="https://img.shields.io/badge/lint-ruff-D7FF64.svg?logo=ruff&amp;logoColor=black" alt="Lint: Ruff"></a>
</p>

<p align="center">
  <a href="#quick-start">Quick start</a>
  &nbsp;·&nbsp;
  <a href="./docs/ARCHITECTURE.md">Architecture</a>
  &nbsp;·&nbsp;
  <a href="./docs/commands.md">Commands</a>
  &nbsp;·&nbsp;
  <a href="./docs/operations.md">Operations</a>
  &nbsp;·&nbsp;
  <a href="./SECURITY.md">Security</a>
  &nbsp;·&nbsp;
  <a href="./CONTRIBUTING.md">Contributing</a>
</p>

Send a video or link, choose a preset, and get the result back in Telegram, on TurboViPlay, or both. Enc-v2 runs FFmpeg behind a persistent queue, with tools to inspect tracks, compare encodes, and recover failed jobs without leaving the bot.

```mermaid
flowchart LR
    A["Telegram files, direct links, RSS, or torrents"] --> B["Download, prefetch & probe"]
    B --> C["cgroup-aware FFmpeg 8.x encode or remux"]
    C --> D["Validate final output"]
    D --> E["Telegram and/or TurboViPlay + receipts"]
```

## Engineering highlights

- **1 GiB RAM cgroup-bounded FFmpeg pipelines:** Reads cgroup v2 limits, anonymous/shmem accounting, and PSI pressure (`bot/utils/encode_ram_governor.py`) with optional `/dev/shm` staging (`bot/utils/encode_staging.py`), low-memory Railway presets, and clean subprocess group teardown (`bot/utils/process_lifecycle.py`).
- **50,000-job durable persistence:** Stores queue state in `zlib`-compressed, 4 MiB chunked, SHA-256 checksummed MongoDB manifests settled via `_enc_queue_revision` CAS writes (`bot/utils/mongo_blob.py`, `bot/utils/db_utils.py`), or serialized single-connection SQLite WAL (`bot/utils/sqlite_state.py`) with strict legacy snapshot allowlisting.
- **Crash-safe per-destination delivery receipts:** `UploadCoordinator` (`bot/workers/uploaders/coordinator.py`) reuses a single encode across Telegram and TurboViPlay with failure isolation, split-upload reply chaining, persisted delivery receipts (`bot/workers/uploaders/receipts.py`), and owner reconciliation.
- **Isolated pure-stdlib media extraction:** A 7,118-domain host registry (`bot/utils/media_registry.py`) and deterministic naming contract (`bot/utils/media_naming.py`) have zero third-party or `bot` imports so `python3 -I` workers (`bot/utils/ytdlp_worker.py`) run cleanly behind pinned-IP SSRF validation (`bot/utils/public_http.py`).
- **Zero-`innerHTML` Web Dashboard & Telegram Mini App:** 18 vanilla ES JavaScript modules (`bot/web/js/`) enforced by strict CSP headers, `createElement`/`textContent`/`createElementNS` DOM helpers, CSRF/Origin checks, optional RBAC API keys, and HMAC-SHA256-verified Telegram Mini App launch (`/dashboard`).
- **7-shard CI test suite:** 753 Python test files run across 7 parallel GitHub Actions shards alongside Ruff, isolated `bot/web`/lifecycle Ruff, strict `ResourceWarning`, and `node --check` checks (9/9 checks required on `main`).

## Features

| | What you can do |
| --- | --- |
| **Run a queue** | Prioritize jobs, pick files from a batch, sort episodes, preview changes, and follow the estimated finish time. |
| **Control the encode** | Use FFmpeg presets, target sizes, or resolution ladders. Enable HDR-to-SDR conversion, black-bar cropping, or loudness normalization when you need them. |
| **Work on the media** | Inspect and select tracks, trim by time or chapter, make samples or contact sheets, and compare original and encoded frames with SSIM and PSNR. VMAF is available when FFmpeg supports it. |
| **Automate repeat jobs** | Route releases with RSS and autorules. Match a preset, target size, or priority without setting the same flags every time. |
| **Operate from a browser** | Monitor download, prefetch, encode and upload progress, manage the queue with mobile-friendly cards, and review encoded video history with thumbnails and playback. [Dashboard guide](./docs/operations.md#web-dashboard). |
| **Recover and keep going** | Inspect failed jobs, back up queue settings, and keep queue state in SQLite or MongoDB. Upload destinations are handled separately. |

## Quick start

You’ll need a Telegram bot token from [@BotFather](https://t.me/botfather), an API ID and hash from [my.telegram.org](https://my.telegram.org), and your numeric Telegram user ID.

### Docker

```bash
git clone https://github.com/Ammmae0x/Enc-v2.git
cd Enc-v2
cp .env.sample .env
# Fill in APP_ID, API_HASH, BOT_TOKEN and OWNER in .env.
docker build -t enc-v2 .
docker run -d --name enc-v2 --env-file .env -p 127.0.0.1:8080:8080 enc-v2
docker logs -f enc-v2
```

The port mapping keeps the dashboard on your own machine. Start a private chat with the bot, run `/health`, then send a short video and check `/queue`. Use `/web` for a private dashboard login.

> [!IMPORTANT]
> Keep `.env` out of Git. The command above is a first run, not a durable storage setup. Without MongoDB, queue state lives in `bot_state.sqlite3` in the working directory. Set up [persistent storage and backups](./docs/configuration.md#database-and-persistence) before recreating the container or relying on a hosted deployment.

### Local / VPS deployment

Use Python 3.13 (the version tested by CI; Python 3.11+ supported), and install `ffmpeg`, `ffprobe`, and MediaInfo. With the same `.env` file in place:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m bot
```

See [Deployment and operations](./docs/operations.md#local--vps-deployment) for torrent dependencies, Railway and troubleshooting.

## Commands

| If you want to… | Start here |
| --- | --- |
| Queue media | Send a video to the bot, or use `/l` for a link. Reply to media with `/add -pre fast720 -target 500M` to select a preset and target size. |
| See what runs next | `/queue` for the list and inline manager; `/qplan 10 detail` for estimates. |
| Inspect or compare | `/probe`, `/tracks`, `/compare`, and `/diff`. |
| Edit without leaving Telegram | `/trim 01:24 03:50 -enc`, `/split -ch`, `/norm -i -16 -stereo`, and `/hardsub`. |
| Tune or automate | Use `/preset` for templates, `/autorule` and `/rss` for routing, and `/capfmt`, `/cleanname`, or `/settings` for output preferences. |
| Diagnose or recover | `/health`, `/logs -err`, and `/failed`; back up with `/qexport dm` and restore with `/qimport`. Partial backups require merge. Use `/qimport replace --confirm-empty` only to clear idle jobs with an empty queue. Dashboard Filter Delete requires a fresh preview within five minutes. |

[Browse all commands and flags →](./docs/commands.md)

### `@BotFather` command menu

The bot registers its menu automatically. Expand the copyable list if you need to set it manually in `@BotFather`.

<details>
<summary>Show the command menu</summary>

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
qinfo - Estimate a queue job’s size, encode time and headroom
qfilter - Filter large queues with one-tap bulk actions
qbulk - Run atomic bulk queue edits with 10m undo
qundo - Revert the last bulk queue edit within 10 minutes
qexport - Export UTF-8 JSON backup of queue and config
qimport - Restore JSON queue backup (merge or replace)
batch - View or live-preview queued batches
pause - Pause or unpause encoding globally
pauseafter - Pause queue automatically after the current job finishes
drain - Finish active work and pause new jobs for deployment
cancel - Cancel active encode or download safely
failed - Inspect, retry, or clear failed encode jobs
clear - Remove queue index, range, or all with backup
clean - Stop active encodes and wipe workspace files
sample - Generate multi-clip highlight sample montage
preview - Send a silent animated highlight from a replied video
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
dashboard - Open the Enc-v2 Telegram Mini App dashboard
profile - Save, switch, import or export workflow profiles
qedit - Edit pending jobs with inline controls
wrapped - Generate weekly or monthly Wrapped visual report card
backup - Export or review a configuration backup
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
update - Update status or prepare Railway deployment
nuke - Force-stop bot, torrents, and temp directories
```

</details>

## Configuration

| Setting | Value |
| --- | --- |
| `APP_ID` and `API_HASH` | Your Telegram application credentials |
| `BOT_TOKEN` | Your bot’s token |
| `OWNER` | One or more numeric Telegram user IDs, separated by spaces |
| `UPLOAD_TARGETS` | `telegram` (default), `turbo`, or `telegram,turbo` |
| `TURBO_API_KEY` | Required only when uploading to TurboViPlay |
| `DATABASE_URL` | Optional MongoDB connection string; otherwise the bot uses SQLite |
| `WEB_DASHBOARD_ENABLED` | Set to `false` if you don’t want to run the dashboard |

Optional controls: enable `PIPELINE_OVERLAP` for overlapped processing, use `ENCODE_WINDOW` or `/window` to schedule encoding, and combine `BLOAT_GUARD` with `MAX_OUTPUT_RATIO` to reject output that is too large.

[Browse the configuration reference →](./docs/configuration.md)

[AV1 comparison evidence and limitations →](./docs/research/av1-evidence-map.md) (experimental, report-only).

## Documentation map

| Document | Purpose |
| --- | --- |
| [`docs/ARCHITECTURE.md`](./docs/ARCHITECTURE.md) | V2 media pipeline, storage/durability, security boundaries, and dashboard diagrams |
| [`docs/commands.md`](./docs/commands.md) | Full Telegram command and flag reference |
| [`docs/configuration.md`](./docs/configuration.md) | Environment variables, persistence, backups, and RAM tuning |
| [`docs/operations.md`](./docs/operations.md) | Local/VPS, Railway, web dashboard operations, and troubleshooting |
| [`docs/openapi.yaml`](./docs/openapi.yaml) | OpenAPI 3.1.0 specification for the Control Center API |
| [`SECURITY.md`](./SECURITY.md) | Supported versions, private advisory reporting, and security architecture |
| [`CONTRIBUTING.md`](./CONTRIBUTING.md) | Local setup, Ruff/JS/pytest gates, 7-shard CI overview, and invariants |

## Railway deployment

Connect your fork as a Railway service and use the repository’s Dockerfile. Set the four required variables in **Service → Variables**. For redeploys, plan for persistent storage before relying on the queue or session files. If you enable a dashboard health check, use `/healthz`; keep the public dashboard behind HTTPS.

[Read the Railway and dashboard guide →](./docs/operations.md#railway-deployment)

## Troubleshooting

- **Bot doesn’t respond:** Check the bot token, the numeric `OWNER` ID, and whether the queue is paused.
- **Encoding or uploads fail:** Check `/failed` and `/logs -err`. Confirm the target chat permissions or TurboViPlay credentials.
- **The queue disappears after redeploying:** Check where SQLite is stored, or configure MongoDB for queue persistence. Back up settings and the job journal separately.

[See more common problems →](./docs/operations.md#troubleshooting)

## Related open-source projects

- **[asyncvet](https://github.com/Ammmae0x/asyncvet)** — An MIT-licensed async Python static analyzer and `pytest` event-loop guard extracted from maintaining Enc-v2.

## Source and license

Enc-v2 builds on [Danish CompressorQueue](https://github.com/1Danish-00/CompressorQueue) and uses [wzgram](https://github.com/rjriajul/wzgram) for Telegram. Licensed under the [GNU General Public License v3.0](./License). See [`CHANGELOG.md`](./CHANGELOG.md) for engineering milestones and [`CODE_OF_CONDUCT.md`](./CODE_OF_CONDUCT.md) for community standards.
