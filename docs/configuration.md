# Configuration reference

[← Back to Enc-v2](../README.md) · [Commands](commands.md) · [Deployment and operations](operations.md)

Copy [`.env.sample`](../.env.sample) to `.env` for local deployment, or set the same values under your hosting service’s variables. Keep bot tokens, API credentials, and webhook URLs private. Owner-only runtime preferences can also be changed through `/settings`.

## Required Variables

| Variable | Description |
|----------|-------------|
| `APP_ID` | Telegram API ID from [my.telegram.org](https://my.telegram.org) |
| `API_HASH` | Telegram API Hash from [my.telegram.org](https://my.telegram.org) |
| `BOT_TOKEN` | Telegram bot token from [@BotFather](https://t.me/botfather) |
| `OWNER` | Space-separated user IDs of bot owners (at least one required) |

## Upload destinations

```dotenv
UPLOAD_TARGETS=telegram
# Or: UPLOAD_TARGETS=turbo
# Or: UPLOAD_TARGETS=telegram,turbo
```

When using TurboViPlay, add `TURBO_API_KEY` and optionally `TURBO_FOLDER_ID`. The legacy `UPLOAD_MODE=telegram|turbo|both` setting is accepted when `UPLOAD_TARGETS` is unset. Destinations are handled independently, and TurboViPlay uploads stream from disk.

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `UPLOAD_TARGETS` | str | `telegram` | Comma-separated list of upload destinations (`telegram`, `turbo`) |
| `TURBO_API_KEY` | str | None | TurboViPlay API key (**required** if `turbo` is in `UPLOAD_TARGETS`) |
| `TURBO_FOLDER_ID` | str | None | TurboViPlay folder ID / name |
| `UPLOAD_AS_VIDEO` | bool | False | Force Telegram upload as video (not document) |
| `UPLOAD_VIDEO_AS_SPOILER` | bool | False | Mark video uploads as spoiler |

## Database and persistence

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `DATABASE_URL` | str | None | MongoDB connection URL (if not set, uses local SQLite) |
| `DBNAME` | str | `ENC` | MongoDB database name |

Without `DATABASE_URL`, `python -m bot` opens `bot_state.sqlite3` in the working directory. Use a persistent, writable local volume with SQLite file locking. On Railway, files on the ephemeral filesystem can disappear during redeploys. With MongoDB configured, queue persistence continues to use MongoDB. The settings, quarantine and job journal files retain their existing formats.

The first local startup imports each legacy store once in a single transaction. Supported inputs include `.local_queue.pkl`, `.local_bqueue.pkl`, `.local_qmeta.pkl`, `.local_rssdb.pkl`, `.t_users.pkl`, `.crf.pkl`, `.encode_history.pkl`, `.thumb_override.pkl` and corresponding `.pickle` files. Originals are left in place. An empty initialized queue stays empty. If migration fails, stop the bot, check free space and permissions, and repair the reported snapshot from a trusted backup before retrying.

### Recovery

1. Stop the bot. Keep a copy of the database, any matching `-wal` and `-shm` files, original snapshots, configuration files and job journal together. Never discard a live WAL.
2. To export current SQLite data for a legacy installation, use the configured bot environment and run `python -m scripts.export_local_state recovery --database bot_state.sqlite3` from the repository root. The destination must be new. Keep it private. The export includes hidden pickle files and stored FFmpeg text overrides.
3. For rollback, copy the exported files into a clean, stopped legacy installation with its configuration. For a fresh SQLite import, use a clean working directory containing the verified snapshots and no previous database. Copy media and the journal separately if resuming work. Never import snapshots from untrusted sources.

### Maintenance and backups

Use `/settings maintenance` or the Maintenance button. Profiles retain the first three preferences below. Use `/settings set KEY VALUE` or `/settings reset KEY` to change one preference.

| Key | Default | Effect |
|---|---|---|
| `auto_backup_enabled` | off | Send scheduled gzip JSON backups to the first configured owner by DM |
| `auto_backup_interval_hours` | 24 | Delivery interval from 6 to 168 hours |
| `orphan_cleanup_interval_hours` | 6 | Scan every 1–72 hours, or set 0 to disable. Periodic cleanup skips directories and protects active and journaled paths. It uses a 24-hour minimum age for workspace files. |
| `smart_frame_avoid_black` | on | In the Video tab, retry dark frames at +3 and +6 seconds within the extraction budget |

Owners can use `/qexport dm` for a private snapshot or `/qexport` for ordinary JSON in the current chat. Start the bot privately first so it can send DMs. Reply to the document with `/qimport merge` or `/qimport replace`. Compressed and expanded inputs are each limited to 25 MiB. Portable backups include queue entries, metadata, batches, failed jobs, settings, presets, autorules and quarantine. Media files, credentials and the full SQLite database are separate.

## Encoding, media tools and fallback

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `AUTO_SAMPLE` | bool | `False` | Auto-generate & upload a screenshot-synced highlight reel after completed encodes |
| `AUTO_SAMPLE_MIN_DURATION` | int | `90` | Minimum video duration (seconds) required to trigger `AUTO_SAMPLE` (shorter videos skip cleanly) |
| `AUTO_SAMPLE_ARGS` | str | `-res 480 -q 32 -preset superfast -fps 24` | Lightweight automatic Highlight preview; explicit `-res`, `-q`, `-preset`, `-fps`, `-mute`, `-fast`, `-nostamp` override defaults. Manual `/sample` and main encode are unchanged. |
| `AUTO_SHEET` | bool | `False` | Auto-generate & upload a `4x4` tiled contact sheet photo after completed encodes |
| `AUTO_SPLIT_2GB` | bool | `True` | Automatically split Telegram uploads > `1.95 GiB` into lossless keyframe-aligned parts (Turbo still receives full file) |
| `STALL_TIMEOUT_SEC` | int | `300` | Alert with Retry/Skip/Snooze buttons if active FFmpeg has zero CPU/output progress for N seconds (`0` disables) |
| `FFMPEG_NICE` | int | `10` | POSIX `nice -n <val>` priority increment for FFmpeg (`0`–`19`; `0` disables; safely ignored on Windows) |
| `INTER_JOB_COOLDOWN_SEC` | float | `0` | Optional breathing cooldown (seconds, `0`–`300`, e.g. `15`–`30` on Railway) between consecutive queued jobs |
| `HW_SW_FALLBACK` | bool | `True` | Auto-retry with software encoder (`libx265`/`libx264`/`libsvtav1`) if HW encoder fails at startup (`0` frames) |
| `SMART_REMUX_IF_MATCH` | bool | `False` | Opt-in: swap `-c:v` to `copy` if input matches target codec, within bitrate/height ceilings, and no active video transform applies |
| `SMART_REMUX_MAX_KBPS` | int | `2500` | Maximum source video bitrate (kbps) eligible for Smart Remux v2 (`0` disables bitrate ceiling) |
| `SMART_REMUX_MAX_HEIGHT` | int | `1080` | Maximum source video height (px) eligible for Smart Remux v2 (`0` disables height ceiling) |
| `AUTO_CGROUP_TUNE` | bool | `True` | Choose FFmpeg concurrency and buffering from the CPU quota, live memory pressure and input frame size |
| `ENCODE_SHM_ENABLED` | bool | `True` | Allow private temporary input copies on writable Linux tmpfs when memory checks pass |
| `ENCODE_SHM_MAX_MB` | int | `96` | Maximum input size in MiB for tmpfs staging |
| `PIPELINE_OVERLAP` | bool | `False` | Opt-in 3-stage overlapped pipeline: upload validated Job N in background while Stage 2 encodes Job N+1 (disk-safe, live `/settings` toggle) |
| `HDR_MODE` | str | `auto` | Auto HDR10/HLG → SDR tonemapping guard (`auto`, `hable`, `mobius`, `preserve`, `off`; overridable per job via `-tonemap`) |
| `AUTO_CROP` | bool | `False` | Enable 3-point consensus black-bar auto-cropping globally (overridable per job via `-autocrop`) |

## User Management

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `TEMP_USERS` | str | "" | Space-separated user IDs with temporary access |
| `NO_TEMP_PM` | bool | False | Restrict temporary users to group usage only |
| `DEV` | int | 0 | Developer user ID (special dev commands access) |

## Captions and naming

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

### Telegram video presentation

Open `/settings telegram` in Telegram or **Settings → Telegram Video** in the Dashboard or Mini App. These controls apply to native Telegram video delivery. Enable `/settings set upload_as_video on` if your bot currently uploads as documents.

Set the cover with `/settings set video_cover_mode MODE`. HD video covers are enabled by default.

| Mode | Cover |
|------|-------|
| `smart_frame` | The existing encoded-frame cover behavior. This is the default. |
| `source` | The largest usable original artwork from the container, Telegram video cover or thumbnails, or extractor metadata. |
| `grid_4x4` | Sixteen frames from the original video, arranged in a contact sheet with source timestamps when the tiles have room. |
| `custom` | Your saved thumbnail. As the bot owner, send a photo in a private chat to update it or use `/delthumb` to clear it. |

If the selected artwork is unavailable, the uploader uses the smart frame. The grid skips black frames, keeps the video's display proportions, and defers to the smart frame when the original is unavailable or the sampling budget is exceeded.

The following settings default to off. Enable one with `/settings set KEY on`.

| Setting | Player behavior |
|---------|-----------------|
| `telegram_video_chapters` | Add playable times from chapters present in the delivered video. Videos at least 60 seconds long get quarter-point markers when chapters are missing. |
| `telegram_expandable_details` | Add a collapsible caption section showing codec, resolution, frame rate, bit depth, delivered size, bitrate and track counts when available. |
| `telegram_caption_above_media` | Show the video caption above the player. |
| `telegram_start_at_chapter` | Open the player at the first content chapter after a marked intro, opening or recap when a seek point is available. |

## Download Configuration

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

## Forward Channel

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `FCHANNEL` | int | 0 | Channel ID for auto-forwarding encoded videos |
| `FCHANNEL_STAT` | int | 0 | Message ID in forward channel for live status updates |
| `FCODEC` | str | None | Codec info to display in forwarded posts |
| `FSTICKER` | str | None | Sticker file ID for forwarded channel posts |
| `FBANNER` | bool | False | Increase banner frequency in forward channel |

## RSS

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `RSS_CHAT` | str | `0` | RSS destination chat ID(s) |
| `RSS_DELAY` | int | 60 | RSS polling interval (seconds) |
| `RSS_DIRECT` | bool | True | Auto-process RSS items directly |

### Subscribe and route new releases

RSS watches the feed URLs you subscribe to, rather than searching the web or monitoring Telegram groups. Each feed supplies titles and links to new items. Enc-v2 checks the feed at the configured interval, selects matching items and processes supported source links using the feed's command and preset.

1. Configure `RSS_CHAT` with the destination chat ID (or space-separated chat IDs, optionally using `chat_id:topic_id`). The bot must be able to send messages there. The default value `0` disables polling, including manual checks.
2. In the web dashboard, open **RSS → Add Feed**. Enter a unique name and the provider's RSS feed URL, select an optional encode preset, and add any title filters.
3. The first successful web poll records the most recent item as the starting cursor; it does not import the feed's existing backlog. New matching entries are handled on subsequent polls. Pausing a feed stops subsequent deliveries (one already in flight can finish); resuming it continues monitoring. Keep the interval short enough that the provider still retains new entries between polls.
4. By default, `RSS_DIRECT=True` sends the generated command to the destination and invokes the queue handler directly. Set `RSS_DIRECT=False` to send the command without that direct enqueue step for new subscriptions. Telegram subscriptions can also override this setting individually.
5. Use **Check Feeds Now** to request a poll without waiting for the regular interval. A running scheduled or manual poll is not started a second time. **Pause/Resume** controls an individual feed without stopping the bot's other scheduled jobs.

For example, an include filter `1080p|HEVC or x265` accepts items whose titles contain `1080p` and either `HEVC` or `x265`. An exclude filter `CAM|720p` rejects titles containing either excluded term. Matching is case-insensitive, and `|` separates filter groups while lowercase ` or ` separates alternatives inside a group. Leave filters blank to accept any title.

For Telegram controls, send `/rss -l` to list subscriptions or `/rss -g MyFeed -a 5` to inspect up to five recent feed entries without enqueueing them. See [the RSS command reference](commands.md#rss-anime--system-admin) for subscription, edit and delete commands.

If the web dashboard reports that RSS_CHAT is not configured, adding a feed alone will not enable automatic checks. Check that the destination is configured and that the feed is Active rather than Paused.

## AniList and metadata

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `USE_ANILIST` | bool | True | Enable AniList metadata fetching |
| `THUMBNAIL` | str | None | URL for default thumbnail |

## Logging, limits and display controls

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

## Telegram API

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `FLOOD_SLEEP_THRESHOLD` | int | 600 | Telegram flood wait threshold (seconds) |
| `TELEGRAPH_API` | str | `https://api.telegra.ph` | Telegraph API URL |
| `TELEGRAPH_AUTHOR` | str | None | Telegraph author (format: `name\|url`) |

## Updates

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `ALWAYS_DEPLOY_LATEST` | bool | False | Auto-update from upstream on startup |
| `ALWAYS_UPDATE_PY_REQ` | bool | False | Reinstall Python requirements during update |
| `UPSTREAM_REPO` | str | `https://github.com/Nubuki-all/Enc` | Upstream repository URL |
| `UPSTREAM_BRANCH` | str | `main` | Upstream branch |

## Advanced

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

## Memory and retry controls

Check `/health` or the dashboard’s encode card to see the launch tier, decision reason, thread limit and current governor state. Eligible jobs on a 1 GiB container use these thresholds.

| Launch tier | Selection |
|---|---|
| `BOOST` | At least 380 MiB available, low usage and room for the estimated buffers. Up to 1080p for x264 and 8-bit x265, or 720p for 10-bit x265 and SVT-AV1. |
| `BALANCED` | At least 260 MiB available and room for moderate buffering. |
| `CONSERVATIVE` | Pressure, insufficient headroom, large or uncertain frame requirements, unsupported acceleration profile or OOM cooldown. |

The decoder budget uses the source dimensions. A recognized downscale reduces the encoder budget. A 4K source always keeps conservative limits. With at least 320 MiB available in either accelerated tier, x265 can use up to four CPU workers for parallel rows. It still encodes one frame at a time unless an 8-bit job at 720p or below qualifies for `BOOST`. Smaller explicit thread limits take precedence.

The bot falls back to static limits when cgroup v2 memory statistics or pressure stall information (PSI) are unavailable. A detected OOM starts a ten-minute cooldown in the running bot process. Automatic retries retain the existing low-memory profiles.

The governor samples memory every 2.5 seconds. It backs off immediately and requires two consecutive readings before increasing concurrency. Codec settings stay fixed while FFmpeg runs.

- `LOW_USAGE` requires usage below 68%, combined anonymous and shared memory below 52% and ten-second PSI averages below 1.5% for some stalls and 0.3% for full stalls. With at least 300 MiB available the governor requests 24 MiB of read-ahead. The window grows to 48 MiB when at least 450 MiB is available and file cache is below 320 MiB.
- `PRESSURE` starts below 300 MiB available or at 80% usage, 70% combined anonymous and shared memory, 5% some stalls or 1% full stalls. The governor holds background prefetch, serializes new heavy preview work and asks the kernel to evict consumed cache pages. Output requests cover at least 16 MiB and leave the most recent 4 MiB untouched.
- `MODERATE` stops read-ahead requests.

Tmpfs copies count against the cgroup limit. Staging requires at least 384 MiB free and at least 3.5 times the input size plus 256 MiB. The bot also checks free tmpfs space and verifies the launch budget after copying. It preserves the original file for retries and removes private copies at attempt exit or during the next startup sweep. Set `ENCODE_SHM_ENABLED=False` to disable copies independently.

Under `/settings` → Maintenance, `prefetch_max_ram_pct` defaults to 80 (50–95 or 0 to disable). Prefetch waits while an encoder is active and RAM is at or above that percentage; nested finite cgroup limits use the highest ancestor pressure percentage, and the optional quality retry respects the same limit. Available memory is capped by actual host availability as well as the applicable container allowance. SVT-AV1 gets a capped retry after an OOM. Enable `oom_codec_fallback` to allow a final 10-bit HEVC attempt. Enable `anomaly_alerts_enabled` for owner DMs after three failures or a drop below half the previous ten encodes’ average speed. Each alert type has a 30-minute cooldown.

Use `/preset stats` to compare retained history. Try `-pre hevc720_railway` for low-memory 720p HEVC. For opt-in 10-bit AV1, `-pre av1_railway720` caps height at 720p with preset 8/CRF 40, while `-pre av1_railway720_hq` uses CRF 38. For a speed-first alternative, `-pre av1_railway720_fast` uses preset 9/CRF 38. Its lower LP2 memory threshold applies only to the measured 1080p 8-bit H.264 path at 24–30 fps (same filters and bounded concurrency); other inputs retain the conservative governor policy. The source-specific `av1_railway720_uhd8` is an opt-in P9/38 alternative for 3840×2160 HEVC 8-bit SDR sources, with one input decoder thread, LP1 and lookahead 8. The separate opt-in `av1_railway720_hq_lowmem` keeps HQ P8/38 and uses a 16-frame mini-GOP (hierarchical-levels=4), researched for 1080p 8-bit H.264 SDR near 30fps. All five preserve audio and subtitle streams, and use bounded SVT parallelism with measured RAM-dependent capping when automatic cgroup tuning is enabled (recommended). These alternatives do not replace the current preset automatically. The local Media Inspector shows an optional AV1 alternative for verified source geometries matching the neutral SDR benchmark families. For 1080p H.264, advice is limited to near-30fps after an independent 24fps fixture failed the quality comparison; this does not imply that frame rate alone causes the loss, restrict explicit preset selection or change the measured memory floors. It is advisory only, separate from the assigned preset and historical recommendation; unprobed queue metadata, HDR, high-FPS, screen/anime and customized commands do not receive this measured suggestion. Measured unsafe native 4K 10-bit SVT presets 5–13 (P10–13 clamp internally to P9 for the tested landscape/portrait 4K paths), explicit native output sizes, and the verified 1080p H.264-to-4K P9 upscale are blocked on verified containers of 1 GiB or less. The verified 30fps 8-bit native 4K output paths also exceeded the actual Railway decimal 1 GB limit in eight-second tests (landscape HEVC source P8/P9 exceeded 1 GiB; portrait H.264 source P9 exceeded 1 GB). The preflight rejects only recognized measured configurations, without changing output geometry, codec or quality. Select a scaled preset instead. Actual quality, size, encode speed and memory depend on source content and available headroom. Owners can retry failed jobs with +2 CRF, copy mode or the Railway preset for 30 minutes. Quarantined entries remain under `/failed`.

#### Choosing an AV1 option: measured local comparison

The table is a pinned FFmpeg 8.1.3 / SVT-AV1 4.3 **local, synthetic** comparison
against the x265 fast CRF 26, 10-bit reference with the same 720-height
Lanczos and HQDN3D filter, four-second GOP (120 frames at 30fps, 96 at 24fps), and video-only output. Figures are not
production or universal quality guarantees. RSS is peak child process memory,
not the whole Railway cgroup; keep room for the bot and other work.

Native-output safety is distinct from the 720-height comparisons: an
8s neutral UHD HEVC 10-bit 30fps fixture encoded to native UHD P9/38
with LP1, mini-GOP 8 and lookahead 4 peaked at about 1,386 MiB.
Reducing the decoder, filter and encoder to one thread still peaked at
1,352 MiB with either lookahead 0 or 4. Additional 3s tests at lookahead
1, 2, 3, 5, 6 and 7 peaked at approximately 1,219 MiB even with
one decoder, filter and encoder thread. Native P8/38 with mini-GOP 16 and
lookahead 8 peaked at 1,696 MiB. The known P9/38 configuration at every lookahead from 0 through 7 is therefore also rejected in verified small containers,
without rejecting a 720-height downscale or guessing other custom modes.

| Source and duration | Codec / option | Encode time | Output size (MB) | Peak RSS (MiB) | Mean VMAF |
| --- | --- | ---: | ---: | ---: | ---: |
| 1080p H.264 8-bit, 60s | x265 reference | 91.7s | 8.62 | 377 | 94.68 |
| Same | AV1 P9/38 LP1 | 68.0s | 7.36 | 270 | 95.79 |
| Same | AV1 P9/38 LP2 | 47.4s | 7.36 | 421 | 95.79 |
| Same | AV1 P8/38 LP1 (HQ) | 67.6s | 8.11 | 350 | 96.41 |
| Same | AV1 P8/38 LP2 (HQ) | 62.5s | 8.11 | 528 | 96.41 |
| 1080p H.264 8-bit, 180s | x265 reference | 260.4s | 25.87 | 377 | 94.68 |
| Same | AV1 P8/40 LP1 | 196.4s | 19.31 | 350 | 95.95 |
| Same | AV1 P8/40 LP2 | 166.5s | 19.31 | 498 | 95.95 |
| Same | AV1 P9/38 LP1 | 220.6s | 22.11 | 270 | 95.79 |
| Same | AV1 P9/38 LP2 | 149.6s | 22.11 | 401 | 95.79 |
| 1080p H.264 8-bit, mixed scenes 36s | x265 reference | 47.1s | 2.26 | 383 | 94.23 |
| Same | AV1 P8/40 LP1 (Balanced) | 38.7s | 1.73 | 352 | 95.18 |
| Same | AV1 P9/38 LP2 (Fast) | 26.5s | 1.89 | 360 | 94.84 |
| Same | AV1 P8/38 LP1 (HQ) | 41.3s | 2.12 | 351 | 95.41 |
| Independent 1080p H.264 8-bit, 24fps, 60s | x265 reference | 86.8s | 8.85 | 379 | 94.79 |
| Same | AV1 P8/40 LP1 | 63.6s | 5.67 | 350 | 93.99 |
| Same | AV1 P9/38 LP1 | 52.4s | 6.36 | 270 | 93.98 |
| Same | AV1 P9/38 LP2 | 40.7s | 6.36 | 380 | 93.98 |
| Same | AV1 P8/38 LP1 | 62.7s | 7.13 | 349 | 94.62 |
| 4K HEVC 8-bit, 60s | x265 reference | 158.1s | 4.55 | 480 | 95.18 |
| Same | AV1 P9/38 LP1 | 151.9s | 3.03 | 371 | 95.90 |
| Same | AV1 P9/38 LP2 | 225.9s | 3.03 | 514 | 95.90 |
| 4K HEVC 10-bit, 60s | x265 reference | 144.8s | 4.59 | 574 | 95.11 |
| Same | AV1 P9/38 LP1 | 118.9s | 3.05 | 466 | 95.93 |
| Same | AV1 P9/38 LP2 | 112.7s | 3.05 | 614 | 95.93 |
| 4K portrait H.264 8-bit, 60s | x265 reference | 56.8s | 1.45 | 281 | 95.95 |
| Same | AV1 P8/40 LP1 | 50.7s | 0.81 | 248 | 96.81 |
| Same | AV1 P8/40 LP2 | 48.4s | 0.81 | 332 | 96.81 |

Each LP1/LP2 pair in the table produced an identical AV1 elementary stream.
On these components the 4K pairs gained no quality or compression from LP2;
the 8-bit source was slower and the 10-bit source saved about six seconds
with substantially more RAM. Prefer automatic conservative LP1 for UHD.
P9 LP2 was fastest on the 180s 1080p source, but P8/40 LP1 was faster
than P9/38 LP1 on that run and P8 produced a smaller file. Use measured
headroom and source-dependent tradeoffs rather than treating P9 as universally fastest. P8/38 is the quality-oriented setting, not a quality guarantee. Several
30fps tests increased mean VMAF, but SSIM was slightly lower in some cases.
A distinct 4-second synthetic 24fps H.264 fixture repeated to 60 seconds
with the actual GOP96 contradicted the favorable 30fps quality comparisons:
P8/40, P9/38 and P8/38 had lower mean VMAF, and respectively 45, 38 and 28
of 160 paired samples lost more than two VMAF points versus x265. The
tradeoff is source-dependent, not proof that cadence causes the quality
loss. No 1080p advisory below 29.9fps is offered; explicit presets remain available.
In the 180s P9 test, 14 of 150 sampled frames lost more than one VMAF point
versus x265, none lost more than two; the P8/40 test had no decline above one.
The mixed 36s dark/detail/screen fixture had 3/180 paired losses above two
for P9/38, 2/180 for P8/40, and none above two for P8/38. Mean VMAF alone
is not assurance of equivalent detail in every scene.

A separate 12s neutral motion H.264 1080p30 fixture (GOP120, sampled
every three frames) had x265 reference mean VMAF 94.97, output 1.84 MB
and encode time 28.2s. P8/38 LP1 took 16.0s, 1.72 MB, mean 95.23,
but 10/120 paired samples lost more than two VMAF points. P9/38 LP1
took 14.4s, 1.58 MB, mean 94.46, with 17/120 such losses. Near-30fps
therefore does not establish quality equivalence either. The Inspector
reports the adverse evidence alongside the favorable tests; explicit
selection and RAM admission remain independent of quality advice.

On this same fixture, libaom AV1 good-quality speed 8 (CRF36, row-MT,
12-frame lookahead, two threads) produced 0.62 MB at mean VMAF 95.49,
but took 88.3s and had 3/120 losses over two points. At CRF40 it took 66.6s
with lower mean VMAF 93.51. rav1e speed 10 QP120 took 102.9s, 2.63 MB,
mean 94.90 and 574 MiB peak child RSS; QP144 was slower than x265
(95.9s), lower quality (92.92), and 748 MiB peak RSS. These research-only
settings do not show a speed advantage over the SVT options.

Variance Boost was also tested on a neutral low-contrast 18s 1080p24
fixture. The x265 reference took 34.0s, 1.04 MB, mean VMAF 92.62.
P8/38 with boost strength 2 and tune 0 reached 94.56 and no paired sample
lost more than one point, but output grew to 1.83 MB. P8/40 with strength
1 and default PSNR tuning took 19.7s, 1.05 MB, mean 93.73, and no losses
above two points; P8/42 with strength 1 produced 0.87 MB, mean 93.53,
but one of 144 samples lost more than two points. These are source-specific
research candidates, not new stock presets. A separate 12s low-contrast
fractal fixture at 24fps contradicted this result: P8/40, P8/41 and P8/42
with boost strength 1 each lost more than two VMAF points in 20 of 96
paired samples versus x265. Do not enable Variance Boost globally.

The same difficult 24fps fixture was used to test P7 (mini-GOP 16,
LP1). At CRF32 the file was 7.1% smaller than x265 and mean VMAF rose
from 87.31 to 88.05, but 10 of 96 paired samples lost more than two
points. CRF30 still had nine such losses and was 28% larger than x265.
P7/38 on the separate 24s 30fps fractal fixture took 55.7s versus 73.9s
for x265, but produced 6.66 MB versus 5.93 MB, with 50 of 240 paired
losses over two points. Slower presets are not a reliable universal
fidelity fix at the same size.

SVT tune 5 (VMAF) was tested on an 18s neutral 1080p30 mixed-contrast
fixture. The pinned encoder explicitly applies unsharp masking in this
mode. At P8/40, mini-GOP 16 and LP1, ordinary mean VMAF rose from
94.36 (x265) to 96.16, but enhancement-neutral VMAF NEG rose only from
93.06 to 93.22; 16 of 180 paired NEG samples lost more than two points,
and PSNR-Y and SSIM were lower. At CRF38 with tune 5, NEG was 93.77,
but the output was 9.25% larger than x265 with ten such paired losses.
Use [VMAF NEG](https://github.com/Netflix/vmaf/blob/master/resource/doc/models_v0.md#disabling-enhancement-gain-neg-mode)
alongside independent fidelity metrics when enhancement is involved.
Do not add tune 5 as a default based on ordinary VMAF alone.

The HQ lower-memory option is measured against the existing HQ recipe,
not a promise of equivalent quality to x265. In separate 18s motion,
24s fractal and 60s mixed-contrast 1080p30 tests, reducing the mini-GOP
from 32 to 16 saved about 65–66 MiB at LP1 and 53–77 MiB at LP2.
LP2 encode times were 19.7s vs 19.8s, 35.7s vs 36.6s and 61.9s vs
62.4s, and output sizes fell 2.3%, 5.6% and 2.4%, respectively.
The 60s H4 LP2 test used 463 MiB peak child RSS vs 516 MiB for
ordinary HQ LP2; H4 LP1 used 288 MiB vs 353 MiB for ordinary HQ LP1.
Against the x265 reference (129.7s, 8.48 MB, VMAF 94.51), H4 LP2
took 61.9s, 7.89 MB, mean VMAF 95.56, and no paired sample lost
more than two points. No paired VMAF sample lost more than two
points versus the ordinary HQ setting; the fractal test still had
substantial per-frame losses versus x265 and was larger than x265.
The new opt-in profile retains the existing measured HQ headroom floors
(512 MiB LP1, 704 MiB LP2) only for the recognized P8/38 1080p30 H.264
path, with no relaxation of memory safety or automatic preset switches.

On a separate 180s mixed-contrast 1080p30 H.264 fixture, x265 took
384.5s, 25.45 MB, mean VMAF 94.54 and about 380 MiB peak child RSS.
HQ lower-memory P8/38 H4 LP1 took 209.3s, 23.65 MB, mean VMAF 95.56
and 287 MiB peak child RSS; LP2 took 220.4s and 445 MiB with the same
file size and all 900 paired metric values. LP1 used about 158 MiB less
peak RSS than LP2 and took 5% less time on this fixture. Per-second
child RSS medians after the first 20% showed no rising trend over
the remaining test (LP1 about 271→269 MiB; LP2 about 425→420 MiB).
Against x265, LP1 took 46% less time, saved 7% file size, and had
one of 900 paired VMAF losses over two points; mean SSIM was slightly
lower. This is a three-minute local process measurement, not an
hours-long or full-container RAM guarantee. LP2 was marginally faster
on the previous 60s mixed test, so more parallelism is not a universal
speed improvement.

A separate 24s neutral 1080p30 H.264 matrix held HQ lower-memory P8/38,
H4, LP1 and every quality/filter option constant while varying only
decoder/filter thread counts (2/2, 1/2, 2/1, 1/1). All four output files
had the same 3.18 MB size and identical video packet data and timestamps
(SHA-256, 720 packets). Decoder1/filter2 took 30.2s versus 31.3s at
decoder2/filter2; peak child RSS was 278 vs 287 MiB. Decoder2/filter1
was slower at 33.7s. These are one-source results, not sufficient to
rewrite the stock or user-selected thread settings globally.

In the 60s portrait test, P8/40 LP1 and LP2 had identical packet data and
timestamps; LP2 saved only 2.3s with about 84 MiB higher peak child RSS.
None of the 150 sampled frames lost more than one VMAF point versus x265.
Research-only P9/37 LP1 on that same mixed fixture finished in 28.9s, 2.12MB,
mean VMAF 95.01, with one paired frame below −2. P9/36 LP1 (29.0s, 2.37MB,
mean 95.20) had none below −2 but was larger than x265. Neither trial replaces
a stock preset. P9/37 on the 60s 30fps 1080p detail fixture reached VMAF
96.13 with no paired loss above one point, but saved only about 1% of the
x265 output size (8.53MB vs 8.62MB). The existing HQ P8/38 reached 96.41
with no paired loss above one point, saved about 6% of output size, and
LP2 took 62.5s rather than 91.7s for x265. HQ LP1 used 178 MiB less peak
child RSS than LP2 with identical packets and timestamps; it took 67.6s.
In each of the two 4K tests, the 150 sampled frames had no AV1 VMAF score
more than one point below the reference at the same frame. This does not
prove visually identical output. On a separate 8s high-FPS synthetic clip,
P8/44 had a higher average VMAF but seven of 240 sampled frames lost more
than two points, so no automatic high-FPS quality change is recommended.
Screen-content tradeoffs also need separate measurements.

Start with HQ lower RAM for the measured 1080p30 source family when
fidelity is important, or compare Balanced and Fast when file size
and speed matter more. For the measured UHD HEVC 8-bit source, use the
dedicated UHD8 profile and keep its lower decoder/thread budget. Run
`/crftest -profile av1_railway720_hq_lowmem 38` to estimate sample speed
and size without applying the preset. If streaming GOP is enabled and
source cadence is known and unchanged, the stock AV1 sample uses the same
four-second bounded GOP as the encode and reports the frame count.
Sample projections are not
measurements of fidelity; review representative scenes and retain the
existing x265 recipe when the AV1 quality or file size is unacceptable.

For a direct sample comparison against the exact active template, use
`/abtest current av1_railway720_hq_lowmem av1_railway720_fast --dur 15`
on a test video while the worker is idle. The report shows the signed
sample SSIM, speed and size changes versus `current`, plus the worst
SSIM change across matching source windows. A candidate can only match
the baseline if every aligned window, mean SSIM, speed and size is at
least as good. Missing or unequal sample spans do not qualify. This
reuses the existing quality measurements without another FFmpeg pass.
The SSIM/MB leader is an efficiency score, not a recommendation to
sacrifice fidelity. The samples use bounded resources and do not reproduce every
full-job runtime transform; the report does not apply a preset automatically.

For the separately measured 1080p BT.709 HEVC 10-bit source near 30fps,
the foreground prelaunch check uses 576 MiB effective headroom for LP1
and 768 MiB raw headroom for LP2. This applies only to the proven
P8/38 mini-GOP 16 or P9/38 recipe with the same 720-height filter,
explicit GOP120, decoder2/encoder2, bounded filter threads and measured
lookahead. The independent 30s and 60s (12s repeated five times) neutral
tests peaked at about 309 MiB for LP1 and 466 MiB for LP2. The larger
prelaunch reserves include room for growth and other work; they are
not a new memory limit. Automatic LP2 reduction preserves the selected
lookahead, filter, codec and quality, with no lower BOOST threshold.
LP1 with the retained lookahead10 produced identical video packet data
and timestamps to the corresponding LP2 output on both fixtures.
Unknown sources, HDR, unmeasured commands and existing other source
floors retain their prior policy. Optional full-length quality retries
on this source family remain unverified.

The 60s P8/38 mini-GOP 16 LP1 sample took 86.3s vs 148.6s (x265),
7.80 vs 8.02 MB, mean VMAF 95.76 vs 94.60, and no paired sample lost
more than two VMAF points out of 300. The 30s P8/38 sample was 5.6%
larger than x265 and two of 150 samples lost more than two points.
P9/38 LP1 took 76.1s, 7.25 MB, mean VMAF 94.87 on the 60s fixture,
but 15 of 300 sampled frames lost over two points. Neither is a
universal quality-equivalent replacement; retain x265 when necessary.
A separate low-contrast 12s neutral fractal HEVC10 fixture illustrates why
the average is insufficient. P8/38 mini-GOP16 LP1 took 22.2s versus 34.3s
for x265 and produced 1.18 MB versus 1.20 MB. Mean VMAF was 88.19 versus
87.51, but 9 of 60 paired samples lost more than two VMAF points.
P8/40 took 20.7s and produced 0.98 MB, yet 10 of 60 samples lost more
than two points. These tests do not support a blanket CRF increase or
automatic fidelity-equivalent replacement.
For the verified near-30fps BT.709 1080p HEVC10 source, Media Inspector
offers HQ lower RAM as the quality-oriented option and Fast as the
speed-focused alternative, with the adverse size/per-frame findings shown
alongside the favorable measurements. It does not apply either preset or
extrapolate this advice to unverified color metadata, HDR or other cadence.

The measured 30fps UHD AV1 8-bit input → P9/38 LP1 720p output required
about 378 MiB peak child RSS with one decoder thread vs 453 MiB with two,
with identical packets and timestamps over 60s. One decoder thread was
slower (94.4s vs 86.1s), so its benefit is reduced RAM, not speed. The
headroom preflight accounts for this exact source/decoder choice and
keeps LP2 conservative; it does not rewrite explicitly selected decoder
threads or infer behavior for other AV1 source formats.
For the distinct UHD HEVC 8-bit source family, P9/38 LP1 decoder1 took
105.1s vs 131.1s over 60s (CPU 165.7s vs 225.0s, peak 367 vs 371 MiB);
independent 24fps/GOP96 24s input took 36.5s vs 36.8s (CPU 56.6s vs
62.3s, peak 356 vs 372 MiB). Each pair had identical compressed packets
and timestamps; the new UHD8 stock option preserves the lower-memory
configuration, without changing the existing Fast option or active preset.

Caption templates also support `{category}`, `{ssim}`, `{psnr}`, `{crf}`, `{fps}` and `{remux}`. Use `{?ssim}SSIM {ssim}{/ssim}` to omit unavailable scores.

### Content profiling
Enable `SMART_SKIP_EFFICIENT` to allow a compatible stream copy. Cross-codec
preservation also requires `SMART_SKIP_CROSS_CODEC`. The AVC, HEVC and AV1
ceilings in `.env.sample` use video bits per pixel per frame. With at least
three comparable encodes, projected savings at or above
`SMART_SKIP_MIN_SAVINGS_PCT` keep the encode. Otherwise a source under its
ceiling may qualify on metadata alone. Unknown video rates never qualify.
`AUTO_CONTENT_TUNE` adjusts unlocked CRF by one step. The separate per-title adaptive CRF model is not calibrated for AV1; when enabled, it retains the selected AV1 command instead of applying H.26x CRF estimates. The Media Inspector's measured AV1 alternative remains an optional recommendation. Optional
`CONTENT_COMPLEXITY_SAMPLE` uses a short RAM-gated motion probe.
Smart Audio controls stereo cleanup independently. Off preserves the existing
audio command. Review decisions in Telegram and enabled job timelines.
